// 外部官方 CLI 引擎（AGY / Codex / WorkBuddy / 自定义）与 Modot Local MCP 的前端 API 与辅助方法。
import { useQuery, type QueryClient } from "@tanstack/react-query";
import { api, APIError, queryString } from "./client";
import type { Conversation, EngineBinding } from "./generated";

export type CliModelOption = {
  id: string;
  label: string;
  efforts?: string[];
  defaultEffort?: string;
  effortDescriptions?: Record<string, string>;
  effortEmbedded?: boolean;
  embeddedEffort?: string;
  effortTierMap?: Record<string, string>;
};

export type CliQuotaBucket = {
  id: string;
  window: string;
  label: string;
  remainingPercent: number | null;
  resetAt?: string;
  resetIn?: string;
  description?: string;
};

export type CliQuotaGroup = {
  name: string;
  description?: string;
  buckets: CliQuotaBucket[];
};

export type CliQuotaInfo = {
  available: boolean;
  source: string;
  description?: string;
  groups?: CliQuotaGroup[];
  fetchedAt?: number;
  note?: string;
  text?: string;
  raw?: unknown;
  primaryUsedPercent?: number | null;
  primaryResetsAt?: number | string | null;
  secondaryUsedPercent?: number | null;
  secondaryResetsAt?: number | string | null;
  snapshotAt?: number;
};

export type CliEngineInfo = {
  id: string;
  name: string;
  vendor?: string;
  shortBadge?: string;
  icon?: string;
  installHint?: string;
  docsUrl?: string;
  supportsQuotaJson?: boolean;
  supportsLocalSessions?: boolean;
  supportsEffort?: boolean;
  effortHint?: string;
  builtin?: boolean;
  tier?: number;
  enabled: boolean;
  installed: boolean;
  executablePath: string;
  configuredPath: string;
  executableDir: string;
  inProcessPath: boolean;
  inUserPath: boolean;
  version: string;
  defaultModel: string;
  defaultEffort: string;
  roleNote?: string;
  costTier?: "low" | "medium" | "high" | "";
  models: CliModelOption[];
  efforts: string[];
  localSessionsCount: number;
  authNotice?: string;
  authStatus?: {
    authenticated: boolean;
    source: string;
    detail?: string;
  };
  quota?: CliQuotaInfo;
};

export type CliApiProfile = {
  id: string;
  name: string;
  model: string;
  isMain: boolean;
  roleNote?: string;
  costTier?: "low" | "medium" | "high" | "";
};

export type CliDispatchPolicy = {
  inheritParentPermission: boolean;
  allowAutonomousCrossProject: boolean;
  allowAgentCreateProject: boolean;
  maxConcurrentChildren: number;
};

export type McpGroupInfo = {
  id: string;
  label: string;
  description: string;
  enabled: boolean;
};

export type ExternalMcpSnippets = {
  enabled: boolean;
  hasToken: boolean;
  endpoint: string;
  groups: string[];
  mcpJson: string;
  codexAddCommand: string;
  agyAddCommand: string;
};

export type TeamRosterPreset = {
  id: string;
  name: string;
  description?: string;
  builtin?: boolean;
  engines: Record<string, { roleNote: string; costTier: "" | "low" | "medium" | "high" }>;
};

export type WarmPoolSession = {
  engineId: string;
  protocol: string;
  conversationId: string;
  title?: string;
  projectId?: string;
  projectName?: string;
  pid: number;
  alive: boolean;
  busy: boolean;
  turnsServed: number;
  idleSec: number;
  ramMb: number;
  model?: string;
  externalSessionId?: string;
  cwd?: string;
};

export type WarmPoolEngineSummary = {
  engineId: string;
  protocol: string;
  count: number;
  busyCount?: number;
  idleCount?: number;
  maxSessions: number;
  ttlSec: number;
  totalRamMb: number;
  sessions: WarmPoolSession[];
};

export type WarmPoolStatus = {
  ok: boolean;
  totalCount: number;
  busyCount?: number;
  idleCount?: number;
  maxTotal: number;
  totalRamMb: number;
  released?: number;
  skippedBusy?: number;
  notice?: string;
  engines: Record<string, WarmPoolEngineSummary>;
  sessions: WarmPoolSession[];
};

export type CockpitEngineOverview = {
  id: string;
  name: string;
  shortBadge: string;
  installed: boolean;
  authenticated: boolean | null;
  roleNote: string;
  costTier: "" | "low" | "medium" | "high";
  warmSupported: boolean;
  warmProtocol: string;
  warmCount: number;
  warmBusy: number;
  warmIdle: number;
  warmMax: number;
  warmRamMb: number;
};

export type CockpitTotals = {
  runningSessions: number;
  activeSessionCount: number;
  teamCount: number;
  totalWorkers: number;
  installedEngines: number;
  totalEngines: number;
  warmTotal: number;
  warmBusy: number;
  warmIdle: number;
  warmMax: number;
  warmRamMb: number;
};

export type TeamCockpitNode = {
  id: string;
  title: string;
  projectId: string;
  projectName: string;
  engineKind: string;
  engine: string;
  model: string;
  branch: string;
  worktree: boolean;
  state: "running" | "completed" | "failed" | "attention" | "idle";
  added: number;
  removed: number;
  filesChanged: number;
  updatedAt: number;
  archived?: boolean;
  warm?: {
    active: boolean;
    busy: boolean;
    protocol: string;
    ramMb: number;
    turnsServed: number;
    idleSec: number;
  } | null;
};

export type TeamCockpitGroup = {
  controller: TeamCockpitNode;
  children: TeamCockpitNode[];
  summary: {
    total: number;
    running: number;
    completed: number;
    failed: number;
    attention: number;
    totalAdded: number;
    totalRemoved: number;
  };
};

export type TeamCockpitResponse = {
  ok: boolean;
  teams: TeamCockpitGroup[];
  activeSessions?: TeamCockpitNode[];
  engineOverview?: CockpitEngineOverview[];
  totals?: CockpitTotals;
  warmPool: WarmPoolStatus;
  rosterPresets: TeamRosterPreset[];
  activeRosterPresetId?: string;
};

export type CliEnginesSummary = {
  ok: boolean;
  engines: CliEngineInfo[];
  apiProfiles: CliApiProfile[];
  mcpGroups: McpGroupInfo[];
  dispatchPolicy?: CliDispatchPolicy;
  externalMcp: ExternalMcpSnippets;
  rosterPresets?: TeamRosterPreset[];
  activeRosterPresetId?: string;
};

export type CliLocalSession = {
  id: string;
  engine: string;
  title: string;
  cwd: string;
  updatedAt: string | number;
  branch?: string;
  source?: string;
};

export type CliLocalSessionPreview = {
  ok: boolean;
  engine?: string;
  sessionId?: string;
  title?: string;
  cwd?: string;
  messageCount?: number;
  messages?: Array<{ role: string; text: string }>;
  error?: string;
};

export type CliEngineQuota = CliQuotaInfo;

export type CliEngineQuotaResponse = {
  ok: boolean;
  engineId: string;
  quota: CliQuotaInfo | null;
  stale?: boolean;
  refreshing?: boolean;
};

export function engineSupportsQuota(
  eng?: Pick<CliEngineInfo, "id" | "installed" | "supportsQuotaJson"> | null,
): boolean {
  return Boolean(
    eng?.installed &&
      (eng.supportsQuotaJson || eng.id === "agy" || eng.id === "codex" || eng.id === "grok"),
  );
}

export function cliEngineQuotaQueryKey(engineId: string) {
  return ["cli-engines", "quota", engineId] as const;
}

export async function fetchCliEngineQuota(
  engineId: string,
  refresh = false,
): Promise<CliEngineQuotaResponse> {
  const qs = refresh ? "?refresh=1" : "";
  try {
    return await api<CliEngineQuotaResponse>(
      `/api/v2/cli-engines/${queryString(engineId)}/quota${qs}`,
    );
  } catch (err) {
    // 兼容旧后端（尚未提供单引擎 /quota 接口时回退到既有聚合接口）
    if (err instanceof APIError && err.status === 404) {
      const summary = await api<CliEnginesSummary>(
        refresh ? "/api/v2/cli-engines?refresh=1&quota=1" : "/api/v2/cli-engines?quota=1",
      );
      const matched = (summary.engines ?? []).find(e => e.id === engineId);
      return { ok: true, engineId, quota: matched?.quota ?? null };
    }
    throw err;
  }
}

export function useCliEngines(enabled = true) {
  return useQuery({
    queryKey: ["cli-engines"],
    queryFn: () => api<CliEnginesSummary>("/api/v2/cli-engines"),
    enabled,
    staleTime: 60_000,
    gcTime: 10 * 60_000,
    refetchOnWindowFocus: false,
  });
}

export function useCliEngineQuotas(enabled = false) {
  return useQuery({
    queryKey: ["cli-engines", "quotas"],
    queryFn: () => api<CliEnginesSummary>("/api/v2/cli-engines?quota=1"),
    enabled,
    staleTime: 120_000,
    gcTime: 10 * 60_000,
    refetchOnWindowFocus: false,
  });
}

export function useCliEngineQuota(engineId?: string | null, enabled = true) {
  const id = (engineId ?? "").trim();
  return useQuery({
    queryKey: cliEngineQuotaQueryKey(id),
    queryFn: () => fetchCliEngineQuota(id, false),
    enabled: enabled && !!id,
    staleTime: 120_000,
    gcTime: 10 * 60_000,
    refetchOnWindowFocus: false,
    refetchInterval: query => (query.state.data?.refreshing ? 2500 : false),
  });
}

const pendingAuthRefreshEngines = new Map<string, number>();
let authFocusListenerInstalled = false;
let authRefreshQueryClient: QueryClient | null = null;

// 点击外部终端「登录 / 切号」后，在窗口重新获焦时主动刷新一次 auth 与目标引擎余量。
export function scheduleCliAuthRefreshOnFocus(engineId: string, queryClient: QueryClient) {
  authRefreshQueryClient = queryClient;
  pendingAuthRefreshEngines.set(engineId, Date.now());
  if (authFocusListenerInstalled || typeof window === "undefined") return;
  authFocusListenerInstalled = true;
  window.addEventListener("focus", () => {
    const qc = authRefreshQueryClient;
    if (!qc || pendingAuthRefreshEngines.size === 0) return;
    const now = Date.now();
    const readyIds: string[] = [];
    for (const [eid, armedAt] of pendingAuthRefreshEngines.entries()) {
      if (now - armedAt >= 400) {
        readyIds.push(eid);
        pendingAuthRefreshEngines.delete(eid);
      }
    }
    if (!readyIds.length) return;
    void refreshCliEngines(false)
      .then(fresh => {
        qc.setQueryData(["cli-engines"], fresh);
      })
      .catch(() => {
        void qc.invalidateQueries({ queryKey: ["cli-engines"] });
      });
    for (const eid of readyIds) {
      void fetchCliEngineQuota(eid, true)
        .then(res => {
          qc.setQueryData(cliEngineQuotaQueryKey(eid), res);
          if (res.quota) {
            qc.setQueryData<CliEnginesSummary>(["cli-engines", "quotas"], old => {
              if (!old?.engines) return old;
              return {
                ...old,
                engines: old.engines.map(item =>
                  item.id === eid ? { ...item, quota: res.quota ?? undefined } : item,
                ),
              };
            });
          }
        })
        .catch(() => {
          void qc.invalidateQueries({ queryKey: cliEngineQuotaQueryKey(eid) });
        });
    }
  });
}

export async function refreshCliEngines(includeQuota = false) {
  const qs = includeQuota ? "?refresh=1&quota=1" : "?refresh=1";
  return api<CliEnginesSummary>(`/api/v2/cli-engines${qs}`);
}

export async function saveCliEnginesConfig(patch: Record<string, unknown>) {
  return api<CliEnginesSummary>("/api/v2/cli-engines/config", patch);
}

export async function probeCliEngineStatus(engineId: string) {
  return api<{ ok: boolean; engine: CliEngineInfo }>(`/api/v2/cli-engines/${queryString(engineId)}/status`);
}

export async function configureCliUserPath(engineId: string, action: "add" | "remove", directory?: string) {
  return api<{ ok: boolean; message?: string; error?: string; engine: CliEngineInfo }>(
    `/api/v2/cli-engines/${queryString(engineId)}/configure-path`,
    { action, ...(directory ? { directory } : {}) },
  );
}

export async function launchCliOfficialAuth(engineId: string, action: "login" | "logout") {
  return api<{ ok: boolean; notice?: string; error?: string }>(
    `/api/v2/cli-engines/${queryString(engineId)}/auth`,
    { action },
  );
}

export async function listCliLocalSessions(engineId: string, cwd = "") {
  const qs = cwd ? `?cwd=${encodeURIComponent(cwd)}` : "";
  return api<{ ok: boolean; engine: string; sessions: CliLocalSession[] }>(
    `/api/v2/cli-engines/${queryString(engineId)}/local-sessions${qs}`,
  );
}

export async function previewCliLocalSession(engineId: string, sessionId: string) {
  return api<CliLocalSessionPreview>(
    `/api/v2/cli-engines/${queryString(engineId)}/local-sessions/${queryString(sessionId)}`,
  );
}

export async function attachCliLocalSession(
  engineId: string,
  payload: { sessionId: string; title?: string; projectId?: string | null; model?: string; effort?: string },
) {
  return api<Conversation & { ok: boolean; previewMessageCount?: number }>(
    `/api/v2/cli-engines/${queryString(engineId)}/attach-session`,
    payload,
  );
}

export async function setConversationEngine(conversationId: string, engineBinding: EngineBinding | null) {
  return api<Conversation>(
    `/api/v2/conversations/threads/${queryString(conversationId)}/engine`,
    engineBinding ? { engineBinding } : { clear: true },
  );
}

export async function toggleConversationTakeover(conversationId: string, paused: boolean) {
  return api<Conversation & { ok: boolean; supervisorPaused: boolean }>(
    `/api/v2/conversations/threads/${queryString(conversationId)}/takeover`,
    { paused },
  );
}

export function useWarmPoolStatus(enabled = true) {
  return useQuery({
    queryKey: ["cli-engines", "warm-pool"],
    queryFn: () => api<WarmPoolStatus>("/api/v2/cli-engines/warm-pool"),
    enabled,
    staleTime: 4_000,
    refetchInterval: enabled ? 8_000 : false,
    refetchOnWindowFocus: false,
  });
}

export async function releaseWarmPool(payload: {
  conversationId?: string;
  engineId?: string;
  idleOnly?: boolean;
  force?: boolean;
}) {
  return api<WarmPoolStatus>("/api/v2/cli-engines/warm-pool/release", payload);
}

export function useTeamCockpit(enabled = false) {
  return useQuery({
    queryKey: ["cli-engines", "team-cockpit"],
    queryFn: () => api<TeamCockpitResponse>("/api/v2/cli-engines/team-cockpit"),
    enabled,
    staleTime: 3_000,
    refetchInterval: enabled ? 5_000 : false,
    refetchOnWindowFocus: false,
  });
}

export async function saveRosterPreset(payload: {
  id?: string;
  name: string;
  description?: string;
  engines?: Record<string, { roleNote: string; costTier: "" | "low" | "medium" | "high" }>;
}) {
  return api<{ ok: boolean; preset: TeamRosterPreset; presets: TeamRosterPreset[]; activeRosterPresetId: string }>(
    "/api/v2/cli-engines/roster-presets",
    payload,
  );
}

export async function applyRosterPreset(id: string) {
  return api<CliEnginesSummary>("/api/v2/cli-engines/roster-presets/apply", { id });
}

export async function deleteRosterPreset(id: string) {
  return api<{ ok: boolean; presets: TeamRosterPreset[]; activeRosterPresetId: string }>(
    "/api/v2/cli-engines/roster-presets/delete",
    { id },
  );
}

export type EngineBadgeTone =
  | "agy"
  | "codex"
  | "workbuddy"
  | "grok"
  | "claude"
  | "cursor"
  | "gemini"
  | "copilot"
  | "kimi"
  | "qwen"
  | "opencode"
  | "qoder"
  | "api"
  | "custom";

export type CliModelEffortMeta = {
  supported: boolean;
  efforts: string[];
  defaultEffort: string;
  descriptions: Record<string, string>;
  embedded: boolean;
  embeddedEffort: string;
  tierMap: Record<string, string>;
  hint: string;
};

export function resolveCliModelEffortMeta(eng?: CliEngineInfo | null, modelId?: string): CliModelEffortMeta {
  if (!eng || eng.supportsEffort === false) {
    return {
      supported: false,
      efforts: [],
      defaultEffort: "",
      descriptions: {},
      embedded: false,
      embeddedEffort: "",
      tierMap: {},
      hint: eng?.effortHint || "",
    };
  }
  const mid = (modelId ?? eng.defaultModel ?? "").trim();
  const modelObj = (eng.models || []).find(m => m.id === mid);
  const embedded = Boolean(modelObj?.effortEmbedded);
  const tierMap = (modelObj?.effortTierMap && typeof modelObj.effortTierMap === "object") ? modelObj.effortTierMap : {};
  const embeddedEffort = String(modelObj?.embeddedEffort || "").trim().toLowerCase();
  const efforts = Array.isArray(modelObj?.efforts)
    ? modelObj.efforts
    : (Array.isArray(eng.efforts) ? eng.efforts : []);
  const defaultEffort = String(modelObj?.defaultEffort || "").trim().toLowerCase();
  const descriptions = (modelObj?.effortDescriptions && typeof modelObj.effortDescriptions === "object")
    ? modelObj.effortDescriptions
    : {};
  const supported = embedded ? efforts.length > 1 : efforts.length > 0;
  return {
    supported,
    efforts,
    defaultEffort,
    descriptions,
    embedded,
    embeddedEffort,
    tierMap,
    hint: supported ? "" : (eng.effortHint || ""),
  };
}

export function sortCliEnginesForDisplay(engines: readonly CliEngineInfo[]): CliEngineInfo[] {
  return [...engines].sort((a, b) => {
    if (a.installed !== b.installed) return a.installed ? -1 : 1;
    const ta = a.tier ?? 3;
    const tb = b.tier ?? 3;
    if (ta !== tb) return ta - tb;
    return 0;
  });
}

const BUILTIN_CLI_DISPLAY: Record<string, { shortLabel: string; groupLabel: string; glyph: string; tone: EngineBadgeTone }> = {
  agy: { shortLabel: "AGY", groupLabel: "AGY CLI", glyph: "✦", tone: "agy" },
  codex: { shortLabel: "Codex", groupLabel: "Codex CLI", glyph: "⌘", tone: "codex" },
  workbuddy: { shortLabel: "WorkBuddy", groupLabel: "WorkBuddy CLI", glyph: "◆", tone: "workbuddy" },
  grok: { shortLabel: "Grok", groupLabel: "Grok Build CLI", glyph: "◉", tone: "grok" },
  claude: { shortLabel: "Claude", groupLabel: "Claude Code", glyph: "✻", tone: "claude" },
  cursor: { shortLabel: "Cursor", groupLabel: "Cursor CLI", glyph: "◩", tone: "cursor" },
  gemini: { shortLabel: "Gemini", groupLabel: "Gemini CLI", glyph: "✧", tone: "gemini" },
  copilot: { shortLabel: "Copilot", groupLabel: "GitHub Copilot CLI", glyph: "◎", tone: "copilot" },
  kimi: { shortLabel: "Kimi", groupLabel: "Kimi Code CLI", glyph: "◐", tone: "kimi" },
  qwen: { shortLabel: "Qwen", groupLabel: "Qwen Code CLI", glyph: "◇", tone: "qwen" },
  opencode: { shortLabel: "OpenCode", groupLabel: "OpenCode CLI", glyph: "⬡", tone: "opencode" },
  qoder: { shortLabel: "Qoder", groupLabel: "Qoder CLI", glyph: "❖", tone: "qoder" },
};

function detectApiBrandMeta(rawModel: string): { shortLabel: string; glyph: string; tone: EngineBadgeTone } {
  const m = rawModel.trim();
  const low = m.toLowerCase();
  if (!m) return { shortLabel: "API", glyph: "◆", tone: "api" };
  if (low.includes("deepseek")) return { shortLabel: "DeepSeek", glyph: "◆", tone: "api" };
  if (low.includes("grok") || low.includes("xai")) return { shortLabel: "Grok", glyph: "◉", tone: "grok" };
  if (low.includes("claude") || low.includes("anthropic")) return { shortLabel: "Claude", glyph: "✻", tone: "claude" };
  if (low.includes("gemini")) return { shortLabel: "Gemini", glyph: "✦", tone: "agy" };
  if (low.includes("gpt") || /\bo[134]\b/.test(low) || low.includes("openai")) return { shortLabel: "OpenAI", glyph: "⌘", tone: "codex" };
  if (low.includes("qwen")) return { shortLabel: "Qwen", glyph: "◇", tone: "qwen" };
  if (low.includes("kimi") || low.includes("moonshot")) return { shortLabel: "Kimi", glyph: "◐", tone: "kimi" };
  if (low.includes("glm") || low.includes("zhipu")) return { shortLabel: "GLM", glyph: "◈", tone: "api" };
  const compact = m.split(/[:/]/).pop() || m;
  return { shortLabel: compact.length > 14 ? `${compact.slice(0, 13)}…` : compact, glyph: "◆", tone: "api" };
}

export function engineBadgeMeta(binding?: EngineBinding | null): {
  groupKey: string;
  groupLabel: string;
  shortLabel: string;
  detailLabel: string;
  glyph: string;
  tone: EngineBadgeTone;
  isCli: boolean;
} {
  if (!binding || binding.kind === "api") {
    const model = binding?.label || binding?.model || "";
    const brand = detectApiBrandMeta(model);
    return {
      groupKey: "api",
      groupLabel: "Modot 内置 API",
      shortLabel: brand.shortLabel,
      detailLabel: model || "Modot 默认 API",
      glyph: brand.glyph,
      tone: brand.tone,
      isCli: false,
    };
  }
  const eid = (binding.engine || "").toLowerCase();
  const hit = BUILTIN_CLI_DISPLAY[eid];
  const baseLabel = hit?.shortLabel || binding.engine || "CLI";
  const glyph = hit?.glyph || "▸";
  const groupLabel = hit?.groupLabel || `${baseLabel} CLI`;
  const tone: EngineBadgeTone = hit?.tone || "custom";
  const parts = [baseLabel, binding.model || "", binding.effort || ""].filter(Boolean);
  return {
    groupKey: `cli:${eid}`,
    groupLabel,
    shortLabel: baseLabel,
    detailLabel: parts.join(" · "),
    glyph,
    tone,
    isCli: true,
  };
}
