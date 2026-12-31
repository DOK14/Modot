// 调用工作间后端，核对响应形状，并保留可能尚未确认的操作回执。
// 主要引用方包括 `ApplicationSettings.tsx` 和 `ApplicationIcon.tsx`。

import { validateReply } from "./validate";
import type { LinkedWorkroomFile } from "./generated";
import type { StreamOptions, WorkbenchReply, WorkbenchRequest, WorkbenchTransport } from "../../../sdk/typescript/transport";
export { HttpTransport } from "../../../sdk/typescript/transport";
export type { WorkbenchTransport, WorkbenchRequest, WorkbenchReply, StreamOptions } from "../../../sdk/typescript/transport";

export class IpcTransport implements WorkbenchTransport {
  request(request: WorkbenchRequest, file?: File) {
    return window.workbench.request(request, file);
  }
}

let transport: WorkbenchTransport = new IpcTransport();

/** Configure once before the first request. By default the desktop preload owns transport. */
export function setWorkbenchTransport(next: WorkbenchTransport) {
  transport = next;
}

export function workbenchEvents(options?: StreamOptions) {
  if (!transport.events) throw new Error("The selected transport does not support SSE");
  return transport.events(options);
}

export type AppUpdateAsset = {
  fileName: string;
  url: string;
  mirrors: string[];
  sha256: string;
  size: number;
};

export type AppUpdateState = {
  channel: "harness" | "clihub";
  productName: string;
  currentVersion: string;
  platform: string;
  repo: string;
  releaseUrl: string;
  autoCheck: boolean;
  dismissedVersion: string;
  lastCheckedAt: number;
  status: "idle" | "checking" | "up-to-date" | "available" | "downloading" | "downloaded" | "error";
  latest: {
    version: string;
    tag: string;
    publishedAt: string;
    releaseUrl: string;
    notes: string;
  } | null;
  asset: AppUpdateAsset | null;
  source: string;
  progress: { received: number; total: number; percent: number } | null;
  downloadedPath: string;
  downloadedSha256: string;
  error: string;
};

export type AppUpdateCommand =
  | { action: "status" }
  | { action: "check" }
  | { action: "download" }
  | { action: "cancel-download" }
  | { action: "install" }
  | { action: "reveal" }
  | { action: "open-release" }
  | { action: "set-auto-check"; enabled: boolean }
  | { action: "dismiss"; version?: string };

declare global {
  interface Window {
    workbench: {
      installDokan: () => Promise<"ready" | "cancelled" | "restart" | "busy" | "invalid" | "failed" | "newer" | "unavailable">;
      chromeTheme:(theme:string)=>Promise<{theme:string}>;
      interfaceZoom:(percent?:number)=>Promise<import("./InterfaceZoom").InterfaceZoomSetting>;
      closeBehavior:(value?:"background"|"quit")=>Promise<"background"|"quit">;
      appUpdate?: (command: AppUpdateCommand) => Promise<AppUpdateState | { ok: boolean; path?: string; url?: string }>;
      onAppUpdateState?: (callback: (state: AppUpdateState) => void) => () => void;
      edit:(command:"undo"|"redo"|"cut"|"copy"|"paste"|"selectAll")=>Promise<void>;
      onSelectAll?: (callback: (source?: string) => void) => () => void;
      reconnect: () => Promise<{ connected: boolean; restarted: boolean }>;
      request: (r: unknown, attachmentFile?: File) => Promise<{ status: number; body: any }>;
      displayLanguage: (value?: import("./UiLanguage").LanguageChoice) => Promise<import("./UiLanguage").LanguageSetting>;
      language: (command: Record<string,unknown>) => Promise<unknown>;
      onLanguageChanged: (callback: (state: import('./workroomLanguage').LanguageStatus) => void) => () => void;
      bundledGitHub: () => Promise<{id:string; fingerprint:string; path:string; notice?:string}>;
      chooseProject: (purpose?:'work-root'|'project') => Promise<string | null>;
      chooseEditor: () => Promise<{cancelled?:boolean;name?:string}>;
      openOAuth: (url:string) => Promise<void>;
      browser: (command: Record<string, unknown>) => Promise<any>;
      desktopMonitor?: (command: Record<string, unknown>) => Promise<{
        visible?: boolean;
        folded?: boolean;
        pinned?: boolean;
        dismissed?: boolean;
        targetId?: string | null;
      }>;
      macAppUpdate?: (command: Record<string, unknown>) => Promise<{
        ok?: boolean;
        cancelled?: boolean;
        restarting?: boolean;
        packaged?: boolean;
        currentApp?: string | null;
        stableApp?: string;
        atStablePath?: boolean;
        isAdhoc?: boolean;
        signingMode?: string;
        legacyApps?: string[];
        legacyCount?: number;
        removed?: string[];
        sourceApp?: string;
        errorCode?: string;
        error?: string;
      }>;
      onBrowserAgentOpened?: (callback: (info: { conversationId?: string | null; tabId: string; url?: string; title?: string; loadFailed?: boolean; updateOnly?: boolean; closed?: boolean }) => void) => () => void;
      openProjectOutput: (selection: {conversationId: string; id: string}) => Promise<void>;
      revealLocation?: (selection: {
        target:
          | "work-root"
          | "projects-root"
          | "sessions-root"
          | "conversations-root"
          | "data-root"
          | "project-source"
          | "project-sessions"
          | "conversation-folder"
          | "conversation-work-folder"
          | "conversation-worktree"
          | "conversation-assets"
          | "conversation-artifact"
          | "conversation-transcript"
          | "conversation-diagnostics";
        projectId?: string;
        conversationId?: string;
        worktreeId?: string;
        artifactId?: string;
      }) => Promise<{ ok: boolean; path: string; label?: string }>;
      linkedFileAction: (selection: Pick<LinkedWorkroomFile, "conversationId" | "resourceId" | "scopeRevision" | "path" | "absolutePath"> & {
        action:"open" | "choose" | "reveal" | "save"; line?:number;
      }) => Promise<{cancelled?:boolean;path?:string}>;
      openPreview: (selection: {
        conversationId: string;
        previewId: string;
      }) => Promise<{ previewId: string }>;
      openIDE: (w: string, p: string, l: number) => Promise<void>;
      exportOutput: (selection: {
        conversationId: string;
        artifactId?: string;
        versionId?: string;
        attachmentId?: string;
      }) => Promise<{ cancelled?: boolean; path?: string; backup?: string }>;
      artifactVideo: (selection: {
        conversationId: string;
        artifactId: string;
        versionId: string;
      }) => Promise<ArrayBuffer>;
      requestMicrophoneAccess?: () => Promise<{
        status: "granted" | "denied" | "restricted" | "prompt" | "unavailable";
        granted: boolean;
        platform?: string;
      }>;
    };
  }
}
export class APIError extends Error {
  // 保留后端状态、稳定业务码与未确认操作身份，使调用方可读回原回执。
  constructor(
    public status: number,
    public code: string,
    message: string,
    public body?: Record<string, unknown>,
  ) {
    super(message);
  }
}
const storageKey = "workbench-v2-pending";
const SETTLED_RECEIPT_TTL_MS = 10 * 60_000;
const STALE_MISSING_RECEIPT_MS = 60_000;
// 本地保留的操作索引。
// `id` 用于服务端查原回执，`sendKey` 关联发送草稿，`createdAt` 是本地记录创建的 Unix 毫秒。
type Receipt = { id: string; state: string; path?: string; createdAt?: number; updatedAt?: number; sendKey?: string };
export type ReconciledReceipt = {
  id: string;
  path?: string;
  conversationId?: string;
  state: "failed" | "completed" | "unknown";
};
type Reply = WorkbenchReply;
const inFlight = new Set<string>();

export function extractConversationIdFromPath(path?: string): string | undefined {
  if (!path) return undefined;
  const clean = path.split("?", 1)[0];
  const match = clean.match(/^\/api\/v2\/conversations\/threads\/([^/]+)(?:\/|$)/);
  if (!match) return undefined;
  try {
    return decodeURIComponent(match[1]);
  } catch {
    return match[1];
  }
}

// 从本地保留数据恢复待确认或可核对的操作，只接纳结构有效的记录。
function receipts(): Record<string, Receipt> {
  try {
    const data = JSON.parse(localStorage.getItem(storageKey) || "{}");
    if (!data || typeof data !== "object" || Array.isArray(data))
      throw Error("invalid receipt storage");
    const result: Record<string, Receipt> = {};
    for (const [key, value] of Object.entries(data)) {
      if (typeof value === "string" && /^[a-zA-Z0-9_-]{8,128}$/.test(value))
        result[key] = { id: value, state: "unknown" };
      else if (
        value &&
        typeof value === "object" &&
        "id" in value &&
        typeof value.id === "string" &&
        /^[a-zA-Z0-9_-]{8,128}$/.test(value.id)
      )
        result[key] = {
          id: value.id,
          state: "state" in value ? String(value.state) : "unknown",
          path: "path" in value ? String(value.path).slice(0, 2048) : undefined,
          createdAt: "createdAt" in value && Number.isFinite(Number(value.createdAt)) ? Number(value.createdAt) : undefined,
          updatedAt: "updatedAt" in value && Number.isFinite(Number(value.updatedAt)) ? Number(value.updatedAt) : undefined,
          sendKey: "sendKey" in value && typeof value.sendKey === "string" ? value.sendKey : undefined,
        };
      else throw Error("invalid receipt row");
    }
    return result;
  } catch {
    throw new APIError(
      0,
      "receipt_storage",
      "回执存储无法读取或已损坏，已阻止新写请求。请保留当前资料并核对原回执，不要清空后直接重试。",
    );
  }
}

async function receiptHash(value: string) {
  const bytes = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(value));
  return Array.from(new Uint8Array(bytes), v => v.toString(16).padStart(2, "0")).join("");
}

function outstanding(receipt: Receipt) {
  return receipt.state !== "confirmed" && receipt.state !== "notified";
}

// 经主进程查询原操作编号，`sealMissing` 明确选择是否封口仍找不到的请求。
async function operationStates(ids: string[], sealMissing: boolean): Promise<Record<string, string>> {
  const result = await transport.request({
    path: "/api/operations/reconcile", method: "POST", body: { ids, sealMissing },
  });
  if (result.status !== 200 || !result.body?.states)
    throw new APIError(result.status, "receipt_check", "暂时无法核对原请求，已保留输入。");
  return result.body.states;
}

// 同一草稿先核对原请求：已送达就回取原回执，只有封存为未分派才允许发新请求。
async function recoverSend(receipt: Receipt): Promise<Reply | undefined> {
  if (!inFlight.has(receipt.id)) {
    const states = await operationStates([receipt.id], true);
    if (["completed", "queued", "failed", "not_dispatched"].includes(states[receipt.id])) {
      const result = await transport.request({ path: "/api/operations/" + receipt.id });
      const op = result.body?.operation;
      if (op?.id === receipt.id && op.state === "not_dispatched" && op.response?.code === "request_not_dispatched") return undefined;
      if (result.status === 200 && op?.id === receipt.id && op.response && typeof op.code === "number")
        return { status: op.code, body: op.response };
    }
  }
  throw new APIError(202, "unknown", "原发送结果待确认，已保留草稿。请查看对应会话的进度。");
}

// 统一 POST 操作身份、传输和响应契约校验。送达与结果不明时保留原请求供核对。
export async function api<T = any>(
  path: string,
  body?: unknown,
  independent = false,
  operationId?: string,
  acceptsReceipt?: (body: unknown) => boolean,
  attachmentFile?: File,
): Promise<T> {
  const method = body === undefined ? "GET" : "POST";
  let requestId: string | undefined;
  let key = "";
  let hadReceipt = false;
  let result: Reply | undefined;
  let sendKey: string | undefined;
  // 终端/调试等独立输入不做正文去重复用；普通写请求先持久保存身份，再尝试送达。
  if (method === "POST" && independent) requestId = crypto.randomUUID();
  if (method === "POST" && !independent) {
    // An explicit creation attempt keeps its identity even after a reload or a cleared local receipt.
    const payloadKey = path + "\n" + JSON.stringify(body);
    key = await receiptHash(operationId ? operationId + "\n" + payloadKey : payloadKey);
    const draft = body as { text?: unknown } | null;
    if (/^\/api\/v2\/conversations\/threads\/[^/]+\/send$/.test(path) && typeof draft?.text === "string") {
      // Scope and execution revisions may change while the same draft is
      // waiting for its acknowledgement. Keep its original receipt identity.
      sendKey = await receiptHash(path + "\n" + draft.text);
    }
    let saved = receipts();
    const previous = sendKey && !saved[key]
      ? Object.entries(saved).find(([, receipt]) => receipt.sendKey === sendKey &&
          (!operationId || receipt.state !== "queued"))
      : undefined;
    if (previous) {
      const [previousKey, receipt] = previous;
      result = await recoverSend(receipt);
      saved = receipts();
      if (saved[previousKey]?.id !== receipt.id)
        throw new APIError(202, "unknown", "原发送回执已变化，请核对后重试。");
      if (result) {
        key = previousKey;
        requestId = receipt.id;
      } else {
        delete saved[previousKey];
        localStorage.setItem(storageKey, JSON.stringify(saved));
      }
    }
    if (!result) {
      if (!saved[key] && Object.values(saved).filter(outstanding).length >= 256) {
        await reconcileStoredReceipts(true);
        saved = receipts();
      }
      if (!saved[key] && Object.values(saved).filter(outstanding).length >= 256)
        throw new APIError(0, "receipt_capacity", "仍有256项回执待核对，暂时无法提交新请求。");
      hadReceipt = !!saved[key];
      requestId = saved[key]?.id || operationId || crypto.randomUUID();
      saved[key] = {
        ...saved[key], id: requestId, state: "sending", path, sendKey,
        createdAt: saved[key]?.createdAt || Date.now(),
      };
      try {
        localStorage.setItem(storageKey, JSON.stringify(saved));
      } catch {
        throw new APIError(0, "receipt_storage", "无法持久保存请求回执，尚未发送。请释放存储空间并保留输入。");
      }
    }
  }
  if (!result) {
    if (requestId) inFlight.add(requestId);
    try {
      result = await transport.request({ path, method, body, requestId }, attachmentFile);
    // 网络失败不能证明写操作未发生；保留 unknown 回执，让再次提交核对原操作而非盲目重发。
    } catch {
      if (key) {
        const saved = receipts();
        if (saved[key]?.id === requestId) {
          saved[key].state = "unknown";
          try { localStorage.setItem(storageKey, JSON.stringify(saved)); } catch {}
        }
      }
      throw new APIError(
        0,
        "unknown",
        independent
          ? "交互输入结果未确认。请核对终端或调试状态；系统不会自动重放。"
          : method === "POST"
            ? "请求结果未确认。输入已保留；再次提交相同内容会核对原回执。"
            : "本地服务连接中断，已有内容已保留",
      );
    } finally {
      if (requestId) inFlight.delete(requestId);
    }
  }
  if (!result.body || typeof result.body !== "object")
    throw new APIError(502, "protocol", "接口格式不兼容");
  // 有独立运行记录的路由可以确认领取回执，后续状态仍从那条记录读取。
  const accepted = result.status === 202 && acceptsReceipt?.(result.body) === true;
  if (result.status === 200 && !validateReply(path, method, result.body))
    throw new APIError(
      502,
      "protocol",
      "工程接口返回与共享协议不一致；请更新前后端后重试",
    );
  if (key) {
    const saved = receipts();
    if (saved[key]?.id === requestId) {
      // queued/202/版本不兼容都不等于任务完成；已有回执的失败回复也要保留待核对状态。
      if (result.body.queued || result.body.resume?.queued)
        saved[key].state = "queued";
      else if ((result.status === 202 && !accepted) || result.body.code === "client_version" || result.body.code === "data_version" ||
          (hadReceipt && result.status >= 400 && result.body.code !== "request_not_dispatched"))
        saved[key].state = "unknown";
      else delete saved[key];
      try {
        localStorage.setItem(storageKey, JSON.stringify(saved));
      } catch {
        window.dispatchEvent(new Event("workbench-storage-error"));
      }
    }
  }
  if (result.status >= 400 || (result.status === 202 && !accepted) || result.body.ok === false)
    throw new APIError(
      result.status,
      result.body.code || result.body.errorCode || "unknown",
      result.body.error || result.body.message || result.body.why || result.body.note || "操作未完成",
      result.body,
    );
  const queuedSend = result.body.queued && path.match(/^\/api\/v2\/conversations\/threads\/([^/]+)\/send$/);
  if (queuedSend && requestId) trackFollowup(decodeURIComponent(queuedSend[1]), requestId, true);
  return result.body as T;
}
export function clearPendingReceipt(operationId: string) {
  if (!operationId || inFlight.has(operationId)) return;
  let saved: Record<string, Receipt>;
  try {
    saved = receipts();
  } catch {
    return;
  }
  let changed = false;
  for (const [key, row] of Object.entries(saved)) {
    if (row.id === operationId) {
      delete saved[key];
      changed = true;
    }
  }
  if (changed) {
    try {
      localStorage.setItem(storageKey, JSON.stringify(saved));
    } catch {}
  }
}
// The renderer keeps receipt IDs only. Text, dispatch and cancellation come from the original operation.
export function followupIds(owner: string): string[] {
  const ids = loadJSON<unknown>("followup-receipts:" + owner, []);
  return Array.isArray(ids) ? ids.filter((id): id is string => typeof id === "string") : [];
}
export function trackFollowup(owner: string, id: string, retain: boolean) {
  if (!retain) clearPendingReceipt(id);
  const ids = followupIds(owner);
  if (ids.includes(id) === retain) return;
  saveJSON("followup-receipts:" + owner, retain ? [...ids, id] : ids.filter(x => x !== id));
  window.dispatchEvent(new CustomEvent("modot-followup-receipts", {detail: owner}));
}
export const workbenchBootstrapPath = "/api/v2/bootstrap?includeGit=0";
export const wsPath = (id: string, action = "") =>
  "/api/v2/workspaces/" + encodeURIComponent(id) + (action ? "/" + action : "");
export const queryString = (value: string) => encodeURIComponent(value);
let reconciling = false;

// Earlier releases persisted these Atlas operations in the generic request log.
// Their live status now comes from the Atlas view.
function isLegacyAtlasReceipt(row: Receipt) {
  const path = row.path?.split("?", 1)[0] ?? "";
  return /^\/api\/v2\/conversations\/threads\/[^/]+\/atlas-preview\/(sidecar|baseline|publish)$/.test(path);
}

// 批量核对已登记且已离开当前发送栈的请求，根据后端事实更新本地回执，并按 TTL 清理已终态/孤立项防止堆积。
async function reconcileStoredReceipts(sealMissing: boolean): Promise<ReconciledReceipt[]> {
  const stored = receipts();
  const pending = Object.entries(stored)
    .filter(([, row]) => outstanding(row) && !inFlight.has(row.id))
    .slice(0, 256);
  const states = pending.length
    ? await operationStates(pending.map(([, row]) => row.id), sealMissing)
    : {};
  const saved = pending.length ? receipts() : stored;
  const records: ReconciledReceipt[] = [];
  const staleMissing: Array<[string, Receipt]> = [];
  const now = Date.now();
  let changed = false;
  for (const [key, row] of Object.entries(saved)) {
    if (inFlight.has(row.id)) continue;
    if (row.state === "confirmed" && isLegacyAtlasReceipt(row)) {
      delete saved[key];
      changed = true;
      continue;
    }
    if ((row.state === "confirmed" || row.state === "notified")) {
      const settledAt = row.updatedAt ?? row.createdAt ?? 0;
      if (now - settledAt >= SETTLED_RECEIPT_TTL_MS) {
        delete saved[key];
        changed = true;
      }
    }
  }
  for (const [key, original] of pending) {
    const row = saved[key];
    // 核对期间可能有新发送或回执替换，只能更新仍对应原请求且不在传输中的那一项。
    if (row?.id !== original.id || !outstanding(row) || inFlight.has(row.id)) continue;
    const state = states[row.id];
    const conversationId = extractConversationIdFromPath(row.path);
    if (state === "failed" || state === "not_dispatched") {
      if (state === "failed") records.push({ id: row.id, path: row.path, conversationId, state: "failed" });
      delete saved[key];
    } else if (state === "completed") {
      if (row.state === "queued" || isLegacyAtlasReceipt(row)) delete saved[key];
      else {
        row.state = "confirmed";
        row.updatedAt = now;
        records.push({ id: row.id, path: row.path, conversationId, state: "completed" });
      }
    } else if (state === "unknown" && !sealMissing) {
      row.state = "notified";
      row.updatedAt = now;
      records.push({ id: row.id, path: row.path, conversationId, state: "unknown" });
    } else if (state === undefined) {
      if (sealMissing) {
        delete saved[key];
      } else if (now - (row.createdAt ?? 0) >= STALE_MISSING_RECEIPT_MS) {
        staleMissing.push([key, row]);
        continue;
      } else {
        continue;
      }
    } else continue;
    changed = true;
  }
  if (changed) localStorage.setItem(storageKey, JSON.stringify(saved));
  // 超过 60s 仍不存在于后端的孤立回执自动封口清理，防止长期堆积触达 256 上限锁死写操作。
  if (staleMissing.length) {
    let sealedStates: Record<string, string> = {};
    let sealedOk = false;
    try {
      sealedStates = await operationStates(staleMissing.map(([, row]) => row.id), true);
      sealedOk = true;
    } catch {
      // 后端不可达时不误删，留待下次重试
    }
    if (sealedOk) {
      const latest = receipts();
      const sealedAt = Date.now();
      let sealedChanged = false;
      for (const [key, original] of staleMissing) {
        const row = latest[key];
        if (row?.id !== original.id || !outstanding(row) || inFlight.has(row.id)) continue;
        const sealed = sealedStates[row.id];
        const conversationId = extractConversationIdFromPath(row.path);
        if (!sealed || sealed === "not_dispatched" || sealed === "failed") {
          if (sealed === "failed") {
            records.push({ id: row.id, path: row.path, conversationId, state: "failed" });
          }
          delete latest[key];
          sealedChanged = true;
        } else if (sealed === "completed") {
          if (row.state === "queued" || isLegacyAtlasReceipt(row)) delete latest[key];
          else {
            row.state = "confirmed";
            row.updatedAt = sealedAt;
            records.push({ id: row.id, path: row.path, conversationId, state: "completed" });
          }
          sealedChanged = true;
        }
      }
      if (sealedChanged) localStorage.setItem(storageKey, JSON.stringify(latest));
    }
  }
  return records;
}

// 应用重载后只核对原请求是否确已处理，拒绝并发重复核对。
export async function reconcileReceipts(): Promise<ReconciledReceipt[]> {
  if (reconciling) return [];
  reconciling = true;
  try {
    return await reconcileStoredReceipts(false);
  } catch {
    return [];
  } finally {
    reconciling = false;
  }
}
let storageWarning = false;
// 为渲染器保存本地界面值，写入失败只报告一次以免反复打扰。
export function saveJSON(key: string, value: unknown): void;
export function saveJSON(key: string, value: unknown, confirm: true): boolean;
export function saveJSON(key: string, value: unknown, confirm?: true) {
  try {
    localStorage.setItem("workbench-v2-" + key, JSON.stringify(value));
    if (confirm) return true;
  } catch {
    if (!storageWarning) {
      storageWarning = true;
      window.dispatchEvent(new Event("workbench-storage-error"));
    }
    if (confirm) return false;
  }
}
// 旧偏好缺失或不可读取时回到调用方提供的默认值。
export function loadJSON<T>(key: string, fallback: T): T {
  try {
    return (
      JSON.parse(localStorage.getItem("workbench-v2-" + key) || "null") ||
      fallback
    );
  } catch {
    return fallback;
  }
}

export type VoiceSttMode = "auto" | "local_neural" | "provider" | "custom" | "os_native";
export type VoiceActiveTier = "local_neural" | "custom" | "provider" | "os_native" | "none";
export type VoiceAccuracyTier = "high" | "basic" | "none";
export type VoiceLocalModelStatus = "not_installed" | "downloading" | "installed" | "error";
export type VoiceLocalModelStage =
  | ""
  | "runtime"
  | "model"
  | "extracting"
  | "verifying"
  | "ready"
  | "cancelled"
  | "error";

export type VoiceAudioMetrics = {
  durationMs: number;
  rms: number;
  peak: number;
  sampleRate?: number;
  channels?: number;
};

export type VoiceFallbackNotice = {
  code: string;
  message: string;
  canDownloadLocalModel?: boolean;
};

export type VoiceLocalModelInfo = {
  id: string;
  name: string;
  estimatedMb: number;
  installed: boolean;
  runtimeInstalled: boolean;
  modelInstalled: boolean;
  status: VoiceLocalModelStatus;
  progress: number;
  downloadedBytes: number;
  totalBytes: number;
  stage: VoiceLocalModelStage;
  activeMirror: string;
  error: string;
  installDir: string;
  diskBytes: number;
};

export type VoiceProviderCandidate = {
  profileId: string;
  profileName: string;
  providerId: string;
  protocol: string;
  sttModel: string;
  baseUrl: string;
  supported: boolean;
  cachedUnsupported: boolean;
};

export type VoiceOsNativeInfo = {
  available: boolean;
  engine: string;
  label: string;
  accuracyTier: VoiceAccuracyTier;
  platform: string;
};

export type VoiceCustomConfigInfo = {
  configured: boolean;
  source: "none" | "env" | "file";
  baseUrl: string;
  model: string;
  hasApiKey: boolean;
  apiKeyMasked: string;
  hasLocalCmd: boolean;
  mirrorUrl: string;
};

export type VoiceSttSettingsData = {
  mode: VoiceSttMode;
  baseUrl: string;
  model: string;
  hasApiKey: boolean;
  apiKeyMasked: string;
  mirrorUrl: string;
  language: string;
};

export type VoiceStatusResponse = {
  ok: boolean;
  mode: VoiceSttMode;
  activeTier: VoiceActiveTier;
  activeEngine: string;
  activeEngineLabel: string;
  accuracyTier: VoiceAccuracyTier;
  ready: boolean;
  localModel: VoiceLocalModelInfo;
  providers: VoiceProviderCandidate[];
  osNative: VoiceOsNativeInfo;
  custom: VoiceCustomConfigInfo;
  settings: VoiceSttSettingsData;
};

export type VoiceSettingsUpdateRequest = {
  mode?: VoiceSttMode;
  baseUrl?: string;
  apiKey?: string;
  clearApiKey?: boolean;
  model?: string;
  mirrorUrl?: string;
  language?: string;
};

export type VoiceSettingsUpdateResponse = {
  ok: boolean;
  status: VoiceStatusResponse;
};

export type VoiceLocalModelDownloadResponse = {
  ok: boolean;
  started: boolean;
  alreadyInstalled: boolean;
  alreadyDownloading: boolean;
  localModel: VoiceLocalModelInfo;
  status: VoiceStatusResponse;
};

export type VoiceLocalModelCancelResponse = {
  ok: boolean;
  cancelled: boolean;
  localModel: VoiceLocalModelInfo;
  status: VoiceStatusResponse;
};

export type VoiceLocalModelDeleteResponse = {
  ok: boolean;
  deleted: boolean;
  localModel: VoiceLocalModelInfo;
  status: VoiceStatusResponse;
};

export type VoiceTranscribeRequest = {
  audioBase64: string;
  mimeType: string;
  language?: string;
  prompt?: string;
  mode?: VoiceSttMode;
};

export type VoiceTranscribeResponse = {
  ok: boolean;
  text: string;
  engine?: string;
  engineLabel?: string;
  accuracyTier?: VoiceAccuracyTier;
  provider?: string;
  model?: string;
  language?: string;
  durationMs?: number;
  rms?: number;
  peak?: number;
  audioMetrics?: VoiceAudioMetrics;
  fallbackNotice?: VoiceFallbackNotice;
};

export async function transcribeVoice(
  payload: VoiceTranscribeRequest,
): Promise<VoiceTranscribeResponse> {
  return api<VoiceTranscribeResponse>("/api/v2/voice/transcribe", payload, true);
}

export async function getVoiceStatus(): Promise<VoiceStatusResponse> {
  return api<VoiceStatusResponse>("/api/v2/voice/status");
}

export async function saveVoiceSettings(
  payload: VoiceSettingsUpdateRequest,
): Promise<VoiceSettingsUpdateResponse> {
  return api<VoiceSettingsUpdateResponse>("/api/v2/voice/settings", payload, true);
}

export async function startVoiceLocalModelDownload(
  mirrorUrl?: string,
): Promise<VoiceLocalModelDownloadResponse> {
  const payload = mirrorUrl && mirrorUrl.trim() ? { mirrorUrl: mirrorUrl.trim() } : {};
  return api<VoiceLocalModelDownloadResponse>("/api/v2/voice/local-model/download", payload, true);
}

export async function cancelVoiceLocalModelDownload(): Promise<VoiceLocalModelCancelResponse> {
  return api<VoiceLocalModelCancelResponse>("/api/v2/voice/local-model/cancel", {}, true);
}

export async function deleteVoiceLocalModel(): Promise<VoiceLocalModelDeleteResponse> {
  // Electron bridge-v2.cjs only permits GET/POST over workbench:request IPC;
  // use the POST delete alias on IPC and standard DELETE on HTTP transports.
  if (transport instanceof IpcTransport) {
    return api<VoiceLocalModelDeleteResponse>("/api/v2/voice/local-model/delete", {}, true);
  }
  const requestId = crypto.randomUUID();
  let result: Reply;
  try {
    result = await transport.request({
      path: "/api/v2/voice/local-model",
      method: "DELETE",
      requestId,
    });
  } catch {
    throw new APIError(0, "unknown", "本地服务连接中断，请稍后重试。");
  }
  if (!result.body || typeof result.body !== "object") {
    throw new APIError(502, "protocol", "接口格式不兼容");
  }
  if (result.status >= 400 || result.body.ok === false) {
    throw new APIError(
      result.status,
      result.body.code || result.body.errorCode || "unknown",
      result.body.error || result.body.message || result.body.why || result.body.note || "操作未完成",
      result.body,
    );
  }
  return result.body as VoiceLocalModelDeleteResponse;
}

export type OnboardingEngineStatus = {
  id: string;
  name: string;
  vendor?: string;
  shortBadge?: string;
  tier?: number;
  installed: boolean;
  enabled: boolean;
  authenticated: boolean | null;
  authDetail?: string;
  status: "ready" | "needs_login" | "installed" | "not_installed";
  version?: string;
  defaultModel?: string;
  defaultEffort?: string;
  installHint?: string;
  docsUrl?: string;
  models?: Array<{ id: string; label: string }>;
};

export type OnboardingEngineChoice = {
  kind: "cli" | "api";
  engine: string;
  model?: string;
  effort?: string;
};

export type OnboardingStarterTask = {
  id: string;
  titleZh: string;
  titleEn: string;
  summaryZh: string;
  summaryEn: string;
  promptZh: string;
  promptEn: string;
};

export type OnboardingStatusResponse = {
  ok: boolean;
  shouldShow: boolean;
  completed: boolean;
  skipped: boolean;
  completedAt: string | null;
  selectedEngine: OnboardingEngineChoice | null;
  selectedPermissionMode: "ask" | "auto" | "full" | null;
  conversationCount: number;
  defaultEngine: OnboardingEngineChoice;
  permissionMode: "ask" | "auto" | "full";
  permissionRevision: number;
  hasApiModel: boolean;
  mainApiModel: string;
  engines: OnboardingEngineStatus[];
  installedCount: number;
  readyCount: number;
  needsLoginCount: number;
  starterTasks: OnboardingStarterTask[];
};

export type OnboardingCompleteRequest = {
  completed?: boolean;
  skipped?: boolean;
  selectedEngine?: OnboardingEngineChoice | null;
  selectedPermissionMode?: "ask" | "auto" | "full";
  confirmFullAccess?: boolean;
};

export type OnboardingCompleteResponse = {
  ok: boolean;
  shouldShow: boolean;
  completed: boolean;
  skipped: boolean;
  completedAt: string | null;
  selectedEngine: OnboardingEngineChoice | null;
  selectedPermissionMode: "ask" | "auto" | "full" | null;
  permissionMode: "ask" | "auto" | "full";
  permissionRevision: number;
};

export async function fetchOnboardingStatus(
  refresh = false,
): Promise<OnboardingStatusResponse> {
  return api<OnboardingStatusResponse>(
    refresh ? "/api/v2/onboarding/status?refresh=1" : "/api/v2/onboarding/status",
  );
}

export async function completeOnboarding(
  payload: OnboardingCompleteRequest,
): Promise<OnboardingCompleteResponse> {
  return api<OnboardingCompleteResponse>("/api/v2/onboarding/complete", payload, true);
}

export type DesktopTraceStep = {
  stepId: string;
  seq: number;
  ts: number;
  stepKind: string;
  targetId: string;
  targetTitle: string;
  targetExe: string;
  action: string;
  params: Record<string, unknown>;
  ok: boolean;
  errorCode: string;
  error?: string;
  effectVerified: boolean | null;
  elapsedMs: number;
  obsHash: string;
  hasThumbnail: boolean;
  thumbnailFile: string | null;
  frameUrl?: string | null;
  redacted: boolean;
  sensitive: boolean;
};

export type DesktopTraceResponse = {
  ok: boolean;
  conversationId: string;
  steps: DesktopTraceStep[];
  totalSteps: number;
  totalBytes: number;
  maxSteps: number;
  maxBytes: number;
};

export type DesktopTraceFrameResponse = {
  ok: boolean;
  stepId: string;
  mime: string;
  bytes: number;
  sha256: string;
  cacheControl: string;
  dataUrl: string;
};

export type DesktopTraceExportBenchRequest = {
  title?: string;
  category?: string;
  taskId?: string;
};

export type DesktopTraceExportBenchResponse = {
  ok: boolean;
  filename: string;
  benchCase: Record<string, unknown>;
};

export function desktopTraceFrameUrl(sessionId: string, stepId: string): string {
  return (
    `/api/v2/desktop/trace/${encodeURIComponent(sessionId)}` +
    `/frame/${encodeURIComponent(stepId)}`
  );
}

export async function getDesktopTrace(
  sessionId: string,
  limit = 100,
): Promise<DesktopTraceResponse> {
  const safeLimit = Math.max(1, Math.min(500, Math.floor(limit || 100)));
  return api<DesktopTraceResponse>(
    `/api/v2/desktop/trace/${encodeURIComponent(sessionId)}?limit=${safeLimit}`,
  );
}

export async function getDesktopTraceFrame(
  sessionId: string,
  stepId: string,
): Promise<DesktopTraceFrameResponse> {
  return api<DesktopTraceFrameResponse>(desktopTraceFrameUrl(sessionId, stepId));
}

export async function exportDesktopTraceBench(
  sessionId: string,
  opts?: DesktopTraceExportBenchRequest,
): Promise<DesktopTraceExportBenchResponse> {
  return api<DesktopTraceExportBenchResponse>(
    `/api/v2/desktop/trace/${encodeURIComponent(sessionId)}/export-bench`,
    opts ?? {},
    true,
  );
}

export type PlanTodoStatus = "pending" | "in_progress" | "done" | "blocked";

export type PlanTodoItem = {
  id: string;
  title: string;
  status: PlanTodoStatus;
  note?: string;
};

export type PlanTodoSummary = {
  total: number;
  done: number;
  inProgress: number;
  pending: number;
  blocked: number;
  percent: number;
};

export type ConversationPlanResponse = {
  ok: boolean;
  sessionId: string;
  items: PlanTodoItem[];
  revision: number;
  summary: PlanTodoSummary;
  updatedAt: number;
};

export async function getConversationPlan(
  sessionId: string,
): Promise<ConversationPlanResponse> {
  return api<ConversationPlanResponse>(
    `/api/v2/conversations/threads/${encodeURIComponent(sessionId)}/plan`,
  );
}

export type ConversationExportFormat = "markdown" | "html";

export type ConversationExportOptions = {
  includeTools?: boolean;
  includePlan?: boolean;
  title?: string;
};

export type ConversationExportResponse = {
  ok: boolean;
  sessionId: string;
  format: ConversationExportFormat;
  contentType: string;
  filename: string;
  content: string;
  redactionCount: number;
  messageCount: number;
};

export async function exportConversation(
  sessionId: string,
  format: ConversationExportFormat = "markdown",
  options?: ConversationExportOptions,
): Promise<ConversationExportResponse> {
  const payload: Record<string, unknown> = { format };
  if (options?.includeTools !== undefined) payload.includeTools = options.includeTools;
  if (options?.includePlan !== undefined) payload.includePlan = options.includePlan;
  if (options?.title !== undefined) payload.title = options.title;
  return api<ConversationExportResponse>(
    `/api/v2/conversations/threads/${encodeURIComponent(sessionId)}/export`,
    payload,
    true,
  );
}

export type CacheMetricsAggregate = {
  turns: number;
  inputTokens: number;
  cacheReadTokens: number;
  cacheWriteTokens: number;
  hitRate: number;
  estimatedSavingsUsd: number;
};

export type CachePrefixDrift = {
  turnIndex: number;
  prevHash: string;
  nextHash: string;
  cause: string;
  hint: string;
  ts?: number;
  sessionId?: string;
};

export type CachePrefixStability = {
  stable: boolean;
  consecutiveStableTurns: number;
  driftCount: number;
  lastPrefixHash: string;
  drifts: CachePrefixDrift[];
};

export type CacheTurnMetric = {
  ts: number;
  sessionId: string;
  model: string;
  inputTokens: number;
  cacheReadTokens: number;
  cacheWriteTokens: number;
  outputTokens?: number;
  hitRate: number;
  estimatedSavingsUsd: number;
  prefixHash?: string;
};

export type CacheMetricsResponse = {
  ok: boolean;
  global: CacheMetricsAggregate;
  session: CacheMetricsAggregate | null;
  prefixStability: CachePrefixStability;
  recentTurns: CacheTurnMetric[];
};

export async function getCacheMetrics(
  sessionId?: string,
  limitTurns?: number,
): Promise<CacheMetricsResponse> {
  const params = new URLSearchParams();
  if (sessionId) params.set("sessionId", sessionId);
  if (limitTurns !== undefined && Number.isFinite(limitTurns)) {
    params.set("limitTurns", String(Math.max(1, Math.min(500, Math.floor(limitTurns)))));
  }
  const qs = params.toString();
  return api<CacheMetricsResponse>(`/api/v2/metrics/cache${qs ? `?${qs}` : ""}`);
}

export type AuthScope = "read" | "run" | "approve" | "admin";

export type AuthWhoamiResponse = {
  ok: boolean;
  isRoot: boolean;
  tokenId: string | null;
  label: string;
  scopes: AuthScope[];
  grantedScopes: AuthScope[];
  sessionIds: string[] | null;
  expiresAt: number | null;
};

export async function getAuthWhoami(): Promise<AuthWhoamiResponse> {
  return api<AuthWhoamiResponse>("/api/v2/auth/whoami");
}

export type IsolatedDesktopProviderInfo = {
  id: string;
  label: string;
  platform: string;
  available: boolean;
  reason?: string;
  setupHint?: string;
};

export type IsolatedDesktopSession = {
  sessionId: string;
  id?: string;
  provider: string;
  providerLabel?: string;
  status: "running" | "paused" | "stopped" | "error" | string;
  paused: boolean;
  resolution: string;
  width?: number;
  height?: number;
  conversationId?: string;
  pid?: number | null;
  bridgeUrl?: string;
  startedAt?: number;
  updatedAt?: number;
  activeTargetId?: string;
  activeTitle?: string;
  lastActionLabel?: string;
  sensitive?: boolean;
  executionBackend?: string;
  isolatedInput: boolean;
  inputOccupied: boolean;
  focusStolen?: boolean;
  targetCount?: number;
};

export type IsolatedDesktopStatusResponse = {
  ok: boolean;
  backend?: string;
  isolatedInput?: boolean;
  inputOccupied?: boolean;
  focusStolen?: boolean;
  platform?: string;
  defaultProvider?: string;
  providers: IsolatedDesktopProviderInfo[];
  sessions: IsolatedDesktopSession[];
  activeSessionId?: string | null;
  activeCount?: number;
};

export type StartIsolatedDesktopSessionRequest = {
  provider?: string;
  resolution?: string;
  launchCommand?: string;
  bridgeUrl?: string;
  bridgeToken?: string;
  conversationId?: string;
};

export type StartIsolatedDesktopSessionResponse = {
  ok: boolean;
  statusCode?: number;
  sessionId: string;
  session: IsolatedDesktopSession;
  targets?: Array<Record<string, unknown>>;
  executionBackend?: string;
  isolatedInput?: boolean;
  inputOccupied?: boolean;
  focusStolen?: boolean;
};

export type StopIsolatedDesktopSessionResponse = {
  ok: boolean;
  statusCode?: number;
  sessionId: string;
  stopped: boolean;
  alreadyStopped?: boolean;
};

export type IsolatedDesktopControlAction = "pause" | "resume" | "stop";

export type ControlIsolatedDesktopSessionResponse = {
  ok: boolean;
  statusCode?: number;
  sessionId: string;
  action: IsolatedDesktopControlAction | string;
  status: "paused" | "running" | "stopped" | string;
  paused: boolean;
  session?: IsolatedDesktopSession | null;
};

export type IsolatedDesktopFrameResponse = {
  ok: boolean;
  sessionId: string;
  mime?: string;
  imageBase64?: string;
  dataUrl?: string;
  width?: number;
  height?: number;
  resolution?: string;
  title?: string;
  targetId?: string;
  lastActionLabel?: string;
  sensitive: boolean;
  paused?: boolean;
  inputOccupied?: boolean;
  focusStolen?: boolean;
  updatedAt?: number;
  code?: string;
  error?: string;
};

export async function getIsolatedDesktopStatus(): Promise<IsolatedDesktopStatusResponse> {
  return api<IsolatedDesktopStatusResponse>("/api/v2/desktop/isolated/status");
}

export async function startIsolatedDesktopSession(
  payload?: StartIsolatedDesktopSessionRequest,
): Promise<StartIsolatedDesktopSessionResponse> {
  const body: Record<string, unknown> = {};
  if (payload?.provider && payload.provider.trim()) body.provider = payload.provider.trim();
  if (payload?.resolution && payload.resolution.trim()) body.resolution = payload.resolution.trim();
  if (payload?.launchCommand && payload.launchCommand.trim()) {
    body.launchCommand = payload.launchCommand.trim();
  }
  if (payload?.bridgeUrl && payload.bridgeUrl.trim()) body.bridgeUrl = payload.bridgeUrl.trim();
  if (payload?.bridgeToken && payload.bridgeToken.trim()) {
    body.bridgeToken = payload.bridgeToken.trim();
  }
  if (payload?.conversationId && payload.conversationId.trim()) {
    body.conversationId = payload.conversationId.trim();
  }
  return api<StartIsolatedDesktopSessionResponse>(
    "/api/v2/desktop/isolated/sessions",
    body,
    true,
  );
}

export async function stopIsolatedDesktopSession(
  sessionId: string,
): Promise<StopIsolatedDesktopSessionResponse> {
  const encoded = encodeURIComponent(sessionId);
  // Electron bridge-v2.cjs only permits GET/POST over workbench:request IPC;
  // use the POST /stop alias on IpcTransport and standard DELETE on HTTP transports.
  if (transport instanceof IpcTransport) {
    return api<StopIsolatedDesktopSessionResponse>(
      `/api/v2/desktop/isolated/sessions/${encoded}/stop`,
      {},
      true,
    );
  }
  const requestId = crypto.randomUUID();
  let result: Reply;
  try {
    result = await transport.request({
      path: `/api/v2/desktop/isolated/sessions/${encoded}`,
      method: "DELETE",
      requestId,
    });
  } catch {
    throw new APIError(0, "unknown", "本地服务连接中断，请稍后重试。");
  }
  if (!result.body || typeof result.body !== "object") {
    throw new APIError(502, "protocol", "接口格式不兼容");
  }
  if (result.status >= 400 || result.body.ok === false) {
    throw new APIError(
      result.status,
      result.body.code || result.body.errorCode || "unknown",
      result.body.error || result.body.message || result.body.why || result.body.note || "操作未完成",
      result.body,
    );
  }
  return result.body as StopIsolatedDesktopSessionResponse;
}

export async function controlIsolatedDesktopSession(
  sessionId: string,
  action: IsolatedDesktopControlAction,
): Promise<ControlIsolatedDesktopSessionResponse> {
  return api<ControlIsolatedDesktopSessionResponse>(
    `/api/v2/desktop/isolated/sessions/${encodeURIComponent(sessionId)}/control`,
    { action },
    true,
  );
}

export async function getIsolatedDesktopFrame(
  sessionId: string,
): Promise<IsolatedDesktopFrameResponse> {
  return api<IsolatedDesktopFrameResponse>(
    `/api/v2/desktop/isolated/sessions/${encodeURIComponent(sessionId)}/frame?format=json`,
  );
}
