// Use the versioned Workbench routes for the current session and checkout.
import { APIError, api } from "./client";
import type { AtlasSharedProject, EventRow, EvidenceAction, NativeAtlasBaseline, NativeAtlasPage, NativeAtlasSearchResult, NativeAtlasSidecarActivity, NativeAtlasSidecarStatus } from "./generated";
import type { AtlasAnnotationTarget } from "../../../atlas-ui/viewer.js";

export type AtlasOwner = { conversationId: string; resourceId: string; scopeRevision: string };
export type AtlasOpenTarget = {
  conversationId?: string;
  projectId?: string;
  resourceId: string;
  originResourceId?: string;
  scopeRevision?: string;
  checkoutPath?: string;
  checkout?: "local" | "worktree";
  path?: string;
};
export type AtlasFocusRequest = AtlasOpenTarget & { serial: number };
export type AtlasActivity = {
  owner: string;
  latest: string;
  revisions: Readonly<Record<string, string>>;
  runs: readonly { id: string; started?: number }[];
};

const changingTools = new Set([
  "edit_project_file", "write_project_file", "create_project_file", "delete_project_file",
  "download_project_file", "run_project_check", "run_project_shell", "project_process",
  "restore_project_file", "undo_own_project_write",
  "atlas_annotate", "atlas_pin_baseline", "atlas_record_turn",
]);

export function readAtlasActivity(
  owner: string, generation: string, events: readonly EventRow[],
): AtlasActivity {
  const runs = new Map<string, { id: string; started?: number }>();
  const revisions: Record<string, string> = Object.create(null);
  let latest = "";
  for (const event of [...events].reverse()) {
    const run = event.run_id;
    if (!run) continue;
    const runRecord = runs.get(run) ?? { id: run };
    if (event.act === "user" && typeof event.at === "number" && Number.isFinite(event.at))
      runRecord.started = event.at;
    runs.set(run, runRecord);
    if (event.act !== "end" && !(event.act === "action" &&
        typeof event.tool === "string" && changingTools.has(event.tool) &&
        (event.state === "completed" || event.state === "failed" || event.state === "unknown"))) continue;
    const revision = JSON.stringify([generation, event.seq, event.sourceOffset, event.action_id]);
    if (!latest) latest = revision;
    revisions[run] ??= revision;
  }
  return { owner, latest, revisions, runs: [...runs.values()] };
}

// The existing IPC bridge refuses literal double dots. Encode query values, preserving
// a valid project-relative filename with two adjacent dots through the bridge.
export function atlasPart(value: string) {
  return encodeURIComponent(value).replaceAll(".", "%2E");
}

export function atlasThreadPath(conversationId: string) {
  return "/api/v2/conversations/threads/" + atlasPart(conversationId);
}

function atlasParams(params: Record<string, string>) {
  return Object.entries(params).map(([name, value]) => name + "=" + atlasPart(value)).join("&");
}

export function atlasQuery(owner: AtlasOwner, extra: Record<string, string>) {
  return atlasParams({ resourceId: owner.resourceId, scopeRevision: owner.scopeRevision, ...extra });
}

export function atlasPreviewPath(owner: AtlasOwner, query: Record<string, string>) {
  return atlasThreadPath(owner.conversationId) + "/atlas-preview?" + atlasQuery(owner, query);
}

export function loadAtlasSection<T>(owner: AtlasOwner, query: Record<string, string>, signal: AbortSignal) {
  return readAtlasPages<T>(page => atlasPreviewPath(owner, { ...query, ...page }), signal);
}

export function pinAtlasBaseline(owner: AtlasOwner, title?: string) {
  return api<NativeAtlasBaseline>(atlasThreadPath(owner.conversationId) + "/atlas-preview/baseline", {
    resourceId: owner.resourceId, scopeRevision: owner.scopeRevision, title,
  }, true);
}

export const ATLAS_SIDECAR_CHANGED_EVENT = "modot-atlas-sidecar-changed";
export const ATLAS_WORKROOM_SAVED_EVENT = "modot-atlas-workroom-saved";

export function readAtlasSidecarActivity() {
  return api<NativeAtlasSidecarActivity>("/api/v2/atlas/sidecar/activity");
}

export function readAtlasSidecar(owner: AtlasOwner, details = false) {
  return api<NativeAtlasSidecarStatus>(atlasThreadPath(owner.conversationId) + "/atlas-preview/sidecar?" +
    atlasQuery(owner, details ? { details: "1" } : {}));
}

export async function updateAtlasSidecar(owner: AtlasOwner,
  action: { action: "refresh" | "cancel" } | { action: "annotate"; target: AtlasAnnotationTarget }
    | { action: "ask"; path: string; question: string; revision: string }
    | { action: "cancelQuestion"; id: string }) {
  const result = await api<NativeAtlasSidecarStatus>(atlasThreadPath(owner.conversationId) + "/atlas-preview/sidecar", {
    resourceId: owner.resourceId, scopeRevision: owner.scopeRevision, ...action,
  }, true);
  window.dispatchEvent(new Event(ATLAS_SIDECAR_CHANGED_EVENT));
  return result;
}

export async function readAtlasPages<T>(
  partPath: (query: Record<string, string>) => string, signal: AbortSignal, beforePage?: () => Promise<void>,
) {
  let cursor: number | null = 0;
  let pageRevision = "";
  const chunks: string[] = [];
  do {
    if (beforePage) await beforePage();
    signal.throwIfAborted();
    const query: Record<string, string> = cursor > 0 ? { offset: String(cursor), pageRevision } : {};
    const page: NativeAtlasPage = await api(partPath(query));
    signal.throwIfAborted();
    if (page.offset !== cursor || (pageRevision && page.pageRevision !== pageRevision) ||
        (page.nextOffset !== null && page.nextOffset <= cursor)) {
      throw new APIError(409, "atlas_changed", "图谱续读位置或版本已变化，请重新读取。");
    }
    chunks.push(page.chunk);
    pageRevision = page.pageRevision;
    cursor = page.nextOffset;
  } while (cursor !== null);
  if (beforePage) await beforePage();
  signal.throwIfAborted();
  return JSON.parse(chunks.join("")) as T;
}

export const sharedAtlasPath = "/api/v2/atlas/shared-projects";

function sharedAtlasSection(project: AtlasSharedProject, section: string, extra: Record<string, string>) {
  return sharedAtlasPath + "/" + atlasPart(project.id) + "?" + atlasParams({ section, revision: project.revision, ...extra });
}

export function searchSharedAtlas(project: AtlasSharedProject, query: string, filter?: string) {
  return api<NativeAtlasSearchResult>(sharedAtlasSection(project, "search", filter ? { query, filter } : { query }));
}

// 最近预览过的共享图谱总览短期驻留内存（按 id+revision 精确绑定），反复切换共享项目可 0ms 秒开。
const _sharedOverviewCache = new Map<string, unknown>();
const _MAX_SHARED_OVERVIEW_CACHE = 4;

export async function readSharedAtlasPage<T>(
  project: AtlasSharedProject, section: "overview" | "symbols" | "fileSymbols", signal: AbortSignal,
  extra: { path?: string } = {}, beforePage?: () => Promise<void>,
): Promise<T> {
  const read = () => readAtlasPages<T>(cursor =>
    sharedAtlasSection(project, section, { ...extra, ...cursor }), signal, beforePage);
  if (section === "overview") {
    const cacheKey = `${project.id}:${project.revision}`;
    const hit = _sharedOverviewCache.get(cacheKey);
    if (hit !== undefined) {
      _sharedOverviewCache.delete(cacheKey);
      _sharedOverviewCache.set(cacheKey, hit);
      return hit as T;
    }
    const loaded = await read();
    _sharedOverviewCache.set(cacheKey, loaded);
    while (_sharedOverviewCache.size > _MAX_SHARED_OVERVIEW_CACHE) {
      const oldest = _sharedOverviewCache.keys().next().value;
      if (oldest === undefined) break;
      _sharedOverviewCache.delete(oldest);
    }
    return loaded;
  }
  return read();
}

export function refreshSharedAtlas(owner: AtlasOwner) {
  return api(atlasThreadPath(owner.conversationId) + "/atlas-preview/publish", {
    resourceId: owner.resourceId, scopeRevision: owner.scopeRevision,
  }, true);
}

export async function verifyAtlasCheckReceipt(
  conversationId: string, evidenceRef: string, operationId: string, runId: string | null | undefined, signal: AbortSignal,
) {
  signal.throwIfAborted();
  const action = await api<EvidenceAction & { review?: { restricted: boolean } }>(
    atlasThreadPath(conversationId) + "/evidence/" + atlasPart(evidenceRef) + "?fileOffset=0",
  );
  signal.throwIfAborted();
  if (action.review?.restricted) throw new APIError(403, "resource_denied", "原检查回执已不在当前读取范围。");
  if (action.identityKind !== "action" || action.id !== evidenceRef || action.conversationId !== conversationId ||
      !action.runId || (runId && action.runId !== runId) || action.impact?.operationId !== operationId) {
    throw Error("此动作与图谱保留的实测回执不一致。");
  }
  return action.runId;
}
