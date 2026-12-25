/**
 * 受控单文件回环视频流工具：
 * - 识别支持内置流式播放的视频扩展名与 MIME；
 * - 经 Electron IPC 申请本地文件与 Artifact 一次性流票据（不落本地操作回执）；
 * - 严格校验最终喂给 `<video>` 的地址，仅放行回环 `http://127.0.0.1:<port>/api/v2/media/stream/<ticket>`
 *   （以及旧后端 404 回退时的本地 `blob:` URL）。
 */
import { api, APIError } from "./client";

export const STREAMABLE_VIDEO_EXTENSIONS = [
  ".mp4",
  ".m4v",
  ".webm",
  ".mov",
  ".ogv",
  ".mkv",
] as const;

const STREAMABLE_VIDEO_EXT_RE = /\.(mp4|m4v|webm|mov|ogv|mkv)$/i;
const STREAMABLE_VIDEO_MIMES = new Set([
  "video/mp4",
  "video/x-m4v",
  "video/webm",
  "video/quicktime",
  "video/ogg",
  "video/x-matroska",
  "video/matroska",
]);

const TICKET_TOKEN_RE = /^[A-Za-z0-9_-]{32,128}$/;
const STREAM_PATH_RE = /^\/api\/v2\/media\/stream\/[A-Za-z0-9_-]{32,128}$/;
const LOOPBACK_STREAM_URL_RE =
  /^http:\/\/127\.0\.0\.1:(\d{1,5})(\/api\/v2\/media\/stream\/[A-Za-z0-9_-]{32,128})$/;
const LOOPBACK_ORIGIN_RE = /^http:\/\/127\.0\.0\.1:(\d{1,5})$/;
const LOOPBACK_ORIGIN_STORAGE_KEY = "modot-loopback-media-origin";

let rememberedLoopbackOrigin = "";

function isValidPort(portText: string): boolean {
  const port = Number(portText);
  return Number.isInteger(port) && port >= 1 && port <= 65535;
}

function readRememberedLoopbackOrigin(): string {
  if (rememberedLoopbackOrigin) return rememberedLoopbackOrigin;
  try {
    const stored = sessionStorage.getItem(LOOPBACK_ORIGIN_STORAGE_KEY) || "";
    const match = LOOPBACK_ORIGIN_RE.exec(stored);
    if (match && isValidPort(match[1])) {
      rememberedLoopbackOrigin = stored;
      return stored;
    }
  } catch {
    // 忽略存储不可用环境
  }
  if (typeof window !== "undefined") {
    const { protocol, hostname, port } = window.location;
    if (protocol === "http:" && hostname === "127.0.0.1" && isValidPort(port)) {
      const origin = `http://127.0.0.1:${port}`;
      rememberedLoopbackOrigin = origin;
      return origin;
    }
  }
  return "";
}

function saveRememberedLoopbackOrigin(origin: string): void {
  const match = LOOPBACK_ORIGIN_RE.exec(origin);
  if (!match || !isValidPort(match[1])) return;
  rememberedLoopbackOrigin = origin;
  try {
    sessionStorage.setItem(LOOPBACK_ORIGIN_STORAGE_KEY, origin);
  } catch {
    // 忽略存储不可用环境
  }
}

/** 仅允许合法的本地回环流地址；若服务端仅返回 streamPath，则按已保存回环端口拼接后再过同一正则校验。 */
export function validateLoopbackStreamUrl(
  streamUrl?: unknown,
  streamPath?: unknown,
): string {
  const rawUrl = typeof streamUrl === "string" ? streamUrl.trim() : "";
  if (rawUrl) {
    const match = LOOPBACK_STREAM_URL_RE.exec(rawUrl);
    if (!match || !isValidPort(match[1])) {
      throw new Error("视频流地址未通过本地回环安全校验");
    }
    saveRememberedLoopbackOrigin(`http://127.0.0.1:${match[1]}`);
    return rawUrl;
  }

  const rawPath = typeof streamPath === "string" ? streamPath.trim() : "";
  if (rawPath && STREAM_PATH_RE.test(rawPath)) {
    const origin = readRememberedLoopbackOrigin();
    if (origin) {
      const candidate = `${origin}${rawPath}`;
      const match = LOOPBACK_STREAM_URL_RE.exec(candidate);
      if (match && isValidPort(match[1])) {
        return candidate;
      }
    }
  }

  throw new Error("视频流地址未通过本地回环安全校验");
}

/** 播放器兜底守卫：仅允许受控本地回环视频流或本地 Blob URL 进入 `<video src>`。 */
export function isAllowedVideoSrc(src?: string): boolean {
  if (!src) return false;
  if (src.startsWith("blob:")) return true;
  const match = LOOPBACK_STREAM_URL_RE.exec(src);
  return !!match && isValidPort(match[1]);
}

function cleanPathSuffix(path?: string): string {
  if (!path) return "";
  const withoutHash = path.split("#", 1)[0];
  const withoutQuery = withoutHash.split("?", 1)[0];
  return withoutQuery.replace(/\\/g, "/").trim();
}

export function isStreamableVideoPath(path?: string): boolean {
  const cleaned = cleanPathSuffix(path);
  if (!cleaned || cleaned.endsWith("/")) return false;
  return STREAMABLE_VIDEO_EXT_RE.test(cleaned);
}

export function isStreamableVideoMime(mime?: string): boolean {
  if (!mime) return false;
  const normalized = mime.split(";", 1)[0].trim().toLowerCase();
  return STREAMABLE_VIDEO_MIMES.has(normalized);
}

export function isStreamableVideoFile(path?: string, mimeType?: string): boolean {
  return isStreamableVideoPath(path) || isStreamableVideoMime(mimeType);
}

export function isArtifactVideo(mime?: string, extension?: string): boolean {
  if (typeof mime === "string" && mime.trim().toLowerCase().startsWith("video/")) {
    return true;
  }
  return isStreamableVideoPath(extension);
}

export function videoExtensionBadge(pathOrName?: string, mime?: string): string {
  const cleaned = cleanPathSuffix(pathOrName);
  const extMatch = /\.([a-z0-9]{2,6})$/i.exec(cleaned);
  if (extMatch) return extMatch[1].toUpperCase();
  const normalized = (mime || "").split(";", 1)[0].trim().toLowerCase();
  if (normalized === "video/mp4" || normalized === "video/x-m4v") return "MP4";
  if (normalized === "video/webm") return "WEBM";
  if (normalized === "video/quicktime") return "MOV";
  if (normalized === "video/ogg") return "OGV";
  if (normalized === "video/x-matroska" || normalized === "video/matroska") return "MKV";
  return "VIDEO";
}

export function formatVideoBytes(bytes?: number): string {
  if (typeof bytes !== "number" || !Number.isFinite(bytes) || bytes < 0) return "";
  if (bytes >= 1024 * 1024 * 1024) return `${(bytes / (1024 * 1024 * 1024)).toFixed(2)} GB`;
  if (bytes >= 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
  if (bytes >= 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${Math.round(bytes)} B`;
}

export function formatVideoDuration(seconds?: number): string {
  if (typeof seconds !== "number" || !Number.isFinite(seconds) || seconds < 0) return "";
  const total = Math.floor(seconds);
  const hrs = Math.floor(total / 3600);
  const mins = Math.floor((total % 3600) / 60);
  const secs = total % 60;
  const pad = (n: number) => String(n).padStart(2, "0");
  return hrs > 0 ? `${hrs}:${pad(mins)}:${pad(secs)}` : `${pad(mins)}:${pad(secs)}`;
}

export type VideoStreamTicket = {
  ok: true;
  ticket: string;
  streamPath: string;
  streamUrl: string;
  mime: string;
  sizeBytes: number;
  fileName: string;
  expiresInSec: number;
};

export type LinkedVideoTicketRequest = {
  conversationId: string;
  path: string;
  resourceId?: string;
  scopeRevision?: string;
  absolutePath?: string;
};

export type ArtifactVideoTicketRequest = {
  conversationId: string;
  artifactId: string;
  versionId: string;
};

export type ResolvedArtifactVideo = {
  src: string;
  mode: "stream" | "blob";
  mime: string;
  sizeBytes?: number;
  fileName?: string;
  expiresInSec?: number;
  revoke?: () => void;
};

function normalizeTicketResponse(raw: unknown): VideoStreamTicket {
  if (!raw || typeof raw !== "object") {
    throw new Error("视频票据响应无效");
  }
  const obj = raw as Record<string, unknown>;
  if (obj.ok !== true) {
    throw new Error("视频票据响应无效");
  }
  const ticket = typeof obj.ticket === "string" ? obj.ticket.trim() : "";
  const streamPath = typeof obj.streamPath === "string" ? obj.streamPath.trim() : "";
  if (!TICKET_TOKEN_RE.test(ticket) || !STREAM_PATH_RE.test(streamPath)) {
    throw new Error("视频票据响应无效");
  }
  const streamUrl = validateLoopbackStreamUrl(obj.streamUrl, streamPath);
  const mime = typeof obj.mime === "string" && obj.mime.trim() ? obj.mime.trim() : "video/mp4";
  const sizeBytes =
    typeof obj.sizeBytes === "number" && Number.isFinite(obj.sizeBytes) && obj.sizeBytes >= 0
      ? obj.sizeBytes
      : 0;
  const fileName = typeof obj.fileName === "string" ? obj.fileName : "";
  const expiresInSec =
    typeof obj.expiresInSec === "number" && Number.isFinite(obj.expiresInSec) && obj.expiresInSec > 0
      ? obj.expiresInSec
      : 1800;

  return {
    ok: true,
    ticket,
    streamPath,
    streamUrl,
    mime,
    sizeBytes,
    fileName,
    expiresInSec,
  };
}

/** 申请本地工作区/已授权视频文件的一次性 HTTP Range 流票据。 */
export async function requestLinkedVideoTicket(
  params: LinkedVideoTicketRequest,
): Promise<VideoStreamTicket> {
  const body: Record<string, string> = {
    conversationId: params.conversationId,
    path: params.path,
  };
  if (params.resourceId) body.resourceId = params.resourceId;
  if (params.scopeRevision) body.scopeRevision = params.scopeRevision;
  if (params.absolutePath) body.absolutePath = params.absolutePath;
  const raw = await api<unknown>("/api/v2/workroom/linked-file/video-ticket", body, true);
  return normalizeTicketResponse(raw);
}

/** 申请 Artifact 产物视频的一次性 HTTP Range 流票据。 */
export async function requestArtifactVideoTicket(
  params: ArtifactVideoTicketRequest,
): Promise<VideoStreamTicket> {
  const route =
    `/api/v2/conversations/threads/${encodeURIComponent(params.conversationId)}` +
    `/artifacts/${encodeURIComponent(params.artifactId)}` +
    `/versions/${encodeURIComponent(params.versionId)}/video-ticket`;
  const raw = await api<unknown>(route, {}, true);
  return normalizeTicketResponse(raw);
}

/**
 * 优先走 Artifact `/video-ticket` Range 流式播放；
 * 当旧版后端返回 404 时，平滑回退到 `window.workbench.artifactVideo` Blob 模式。
 */
export async function resolveArtifactVideoSource(
  params: ArtifactVideoTicketRequest & {
    mime?: string;
    fileName?: string;
    sizeBytes?: number;
  },
): Promise<ResolvedArtifactVideo> {
  try {
    const ticket = await requestArtifactVideoTicket({
      conversationId: params.conversationId,
      artifactId: params.artifactId,
      versionId: params.versionId,
    });
    return {
      src: ticket.streamUrl,
      mode: "stream",
      mime: ticket.mime || params.mime || "video/mp4",
      sizeBytes: ticket.sizeBytes || params.sizeBytes,
      fileName: ticket.fileName || params.fileName,
      expiresInSec: ticket.expiresInSec,
    };
  } catch (error) {
    const isNotFound = error instanceof APIError && error.status === 404;
    const loader = window.workbench?.artifactVideo;
    if (!isNotFound || !loader) {
      throw error;
    }
    const bytes = await loader({
      conversationId: params.conversationId,
      artifactId: params.artifactId,
      versionId: params.versionId,
    });
    const mime = params.mime || "video/mp4";
    const objectUrl = URL.createObjectURL(new Blob([bytes], { type: mime }));
    return {
      src: objectUrl,
      mode: "blob",
      mime,
      sizeBytes: bytes.byteLength || params.sizeBytes,
      fileName: params.fileName,
      revoke: () => URL.revokeObjectURL(objectUrl),
    };
  }
}
