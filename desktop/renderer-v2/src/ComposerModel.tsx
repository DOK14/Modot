// 让会话输入区展示带品牌图标的精简模型切换器，并将低频能力诊断折叠以减少操作阻尼。
// 主要引用方包括 `AgentHome.tsx`。
import { useUiLanguage } from "./UiLanguage";
import { useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState, type CSSProperties } from "react";
import { createPortal } from "react-dom";
import { useQuery } from "@tanstack/react-query";
import { api } from "./client";
import { UiIcon } from "./UiIcon";
import { useToast } from "./ui";
import { ModelBrandIcon, detectModelBrand, modelBrandLabel, shortModelLabel } from "./ModelBrandIcon";
import type { EngineBinding } from "./generated";
import {
  engineBadgeMeta,
  resolveCliModelEffortMeta,
  sortCliEnginesForDisplay,
  useCliEngineQuotas,
  useCliEngines,
  type CliEngineInfo,
} from "./cliEnginesApi";
import { CliQuotaCard } from "./CliEnginesSettings";

type ModelCapabilities = {
  totalContextTokens?: number;
  maxInputTokens?: number;
  maxOutputTokens?: number;
  reasoningEfforts?: string[];
  defaultReasoningEffort?: string;
};
type ModelProfile = {
  id: string;
  name: string;
  model: string;
  base_url?: string;
  provider_name?: string;
};
type EffectiveModel = {
  name?: string;
  model: string;
  base_url?: string;
  profileId?: string;
  capabilities?: ModelCapabilities;
  capabilityDiscovery?: boolean;
  adaptiveReasoning?: boolean;
  reasoningEffort?: string;
  reasoningSource?: "env" | "profile" | "credentials";
};
// 模型接口的配置快照。`revision` 用于防止修改覆盖较新的选择，候选列表由同一快照提供。
type ModelConfiguration = {
  revision: string;
  main: string;
  profiles: ModelProfile[];
  effective?: { main?: EffectiveModel };
  error?: string;
};

const modelPendingMessages = {
  select: "正在保存默认模型…",
  reasoning: "正在保存思考档…",
  capabilities: "正在探测模型能力…",
} as const;
type ModelAction = keyof typeof modelPendingMessages;

function formatCompactTokens(value?: number): string {
  if (typeof value !== "number" || value <= 0) return "";
  if (value % (1024 * 1024) === 0) return `${value / (1024 * 1024)}M`;
  if (value >= 1_000_000) return `${(value / 1_000_000).toFixed(value % 1_000_000 === 0 ? 0 : 1)}M`;
  if (value % 1024 === 0) return `${value / 1024}K`;
  if (value >= 1_000) return `${Math.round(value / 1_000)}K`;
  return String(value);
}

export function modelInputCeiling(capabilities?: ModelCapabilities): number | undefined {
  if (!capabilities) return undefined;
  const limits = [capabilities.maxInputTokens, capabilities.totalContextTokens]
    .filter((value): value is number => typeof value === "number" && value > 0);
  return limits.length ? Math.min(...limits) : undefined;
}

export function useComposerModel() {
  const { t } = useUiLanguage();
  const models = useQuery({ queryKey: ["models"], queryFn: () => api<ModelConfiguration>("/api/models") });
  const [pending, setPending] = useState<ModelAction>();
  const [error, setError] = useState<{ action: ModelAction; message: string }>();
  const [probeNotice, setProbeNotice] = useState<{ profileId: string; message: string }>();
  const inFlight = useRef(false);
  const data = models.data;
  const canSelect = !!data?.revision && !models.error && !data.error &&
    !models.isFetching && !pending && error?.action !== "select";

  async function update<T = Record<string, unknown>>(
    action: { act: ModelAction; id: string; role?: "main"; reasoningEffort?: string },
    failure: string,
  ): Promise<{ ok: true; body: T } | { ok: false }> {
    if (!canSelect || !data || inFlight.current) return { ok: false };
    inFlight.current = true;
    setError(undefined);
    if (action.act === "select" || action.act === "capabilities") setProbeNotice(undefined);
    setPending(action.act);
    try {
      const body = await api<T>("/api/models", { ...action, expectedRevision: data.revision });
      await models.refetch({ throwOnError: true });
      return { ok: true, body };
    } catch (cause) {
      setError({ action: action.act, message: cause instanceof Error ? cause.message : failure });
      return { ok: false };
    } finally {
      inFlight.current = false;
      setPending(undefined);
    }
  }

  async function choose(id: string) {
    // 工具栏按钮会立即显示切换后的模型图标与名称，不再额外弹底部提示条遮挡输入区。
    const result = await update({ act: "select", role: "main", id }, t("默认模型未保存，请重新读取当前配置。"));
    return result.ok;
  }

  async function chooseReasoning(id: string, reasoningEffort: string) {
    const result = await update({ act: "reasoning", id, reasoningEffort }, t("思考档未保存。"));
    return result.ok;
  }

  async function discover(id: string) {
    const result = await update<{ capabilities?: ModelCapabilities; capabilitiesEmpty?: boolean }>(
      { act: "capabilities", id },
      t("未能探测当前连接的模型能力。"),
    );
    if (result.ok) {
      const caps = result.body?.capabilities;
      const hasCaps = !!(
        caps &&
        (caps.totalContextTokens || caps.maxInputTokens || caps.maxOutputTokens || caps.reasoningEfforts?.length)
      );
      setProbeNotice({
        profileId: id,
        message: hasCaps
          ? t("已更新当前模型的窗口与思考档能力。")
          : t("端点已找到此模型，但未公开窗口上限或思考档信息。"),
      });
    }
    return result.ok;
  }

  async function refresh() {
    const result = await models.refetch();
    if (!result.error && !result.data?.error) setError(undefined);
  }
  const pendingMessage = pending ? t(modelPendingMessages[pending]) : "";
  return { models, canSelect, pending, pendingMessage, probeNotice, error: error?.message, choose, chooseReasoning, discover, refresh };
}

export function ComposerModel({
  control, sessionBudget, budgetDisabled, onResetSessionBudget, onSettings, onOpenCliSettings, onRequestDetails,
  engineBinding, onEngineBindingChange,
}: {
  control: ReturnType<typeof useComposerModel>;
  sessionBudget?: number;
  budgetDisabled?: boolean;
  onResetSessionBudget?: () => Promise<unknown> | void;
  onSettings: () => void;
  onOpenCliSettings?: () => void;
  onRequestDetails?: () => void;
  engineBinding?: EngineBinding | null;
  onEngineBindingChange?: (binding: EngineBinding | null) => Promise<void> | void;
}) {
  const { t, locale } = useUiLanguage();
  const { toast } = useToast();
  const { models, canSelect, pending, pendingMessage, probeNotice, error, choose, chooseReasoning, discover, refresh } = control;
  const cliEngines = useCliEngines(true);
  const [cliSaving, setCliSaving] = useState(false);
  const [open, setOpen] = useState(false);
  const [switcherTab, setSwitcherTab] = useState<"api" | "cli">(() => (engineBinding?.kind === "cli" ? "cli" : "api"));
  const cliQuotas = useCliEngineQuotas(open && switcherTab === "cli");
  const [popoverStyle, setPopoverStyle] = useState<CSSProperties>({});
  const [filter, setFilter] = useState("");
  const [cliFilter, setCliFilter] = useState("");
  const [showUninstalledCli, setShowUninstalledCli] = useState(false);
  const [resettingBudget, setResettingBudget] = useState(false);
  const host = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const popoverRef = useRef<HTMLElement>(null);
  const panelId = useId();
  const data = models.data;
  const effective = data?.effective?.main;
  const currentModel = effective?.model;
  const activeProfile = data?.profiles?.find(profile => profile.id === data.main);
  const capabilities = effective?.capabilities;
  const efforts = capabilities?.reasoningEfforts ?? [];
  const effort = effective?.reasoningEffort ?? "";
  const defaultEffort = capabilities?.defaultReasoningEffort;
  const profileId = effective?.profileId ?? "";
  const environmentEffort = effective?.reasoningSource === "env";
  const adaptiveHint = t("首轮使用端点默认档，之后由模型根据下一步任务选择思考档。");
  const formatLimit = (value?: number) => typeof value === "number" && value > 0
    ? value.toLocaleString(locale) : t("未知");

  const profiles = data?.profiles ?? [];
  const filteredProfiles = useMemo(() => {
    const q = filter.trim().toLocaleLowerCase();
    if (!q) return profiles;
    return profiles.filter(profile => {
      const brand = detectModelBrand({ model: profile.model, name: profile.name, baseUrl: profile.base_url, providerName: profile.provider_name });
      return `${profile.name} ${profile.model} ${profile.provider_name ?? ""} ${modelBrandLabel(brand)}`.toLocaleLowerCase().includes(q);
    });
  }, [profiles, filter]);

  const updatePopoverPosition = useCallback(() => {
    const btn = trigger.current;
    if (!btn) return;
    const rect = btn.getBoundingClientRect();
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    const margin = 12;
    const gap = 8;
    // 若右侧打开了内置浏览器或侧栏标签页，把弹层右边界严格约束在左侧对话栏内，避免越界被原生 WebContentsView 裁切遮挡。
    let maxRight = vw - margin;
    const rightPane = document.querySelector<HTMLElement>(".side-tabs-pane:not([hidden]), .browser-pane:not([hidden])");
    if (rightPane) {
      const pr = rightPane.getBoundingClientRect();
      if (pr.width > 40 && pr.left > margin + 220 && rect.left < pr.left) {
        maxRight = Math.min(maxRight, pr.left - 8);
      }
    }
    const availW = Math.max(240, maxRight - margin);
    const width = Math.min(352, availW);
    const preferredLeft = rect.left + width <= maxRight ? rect.left : Math.min(rect.right, maxRight) - width;
    const left = Math.round(Math.max(margin, Math.min(preferredLeft, maxRight - width)));
    const spaceAbove = rect.top - margin - gap;
    const spaceBelow = vh - rect.bottom - margin - gap;
    const openUpward = spaceAbove >= 320 || spaceAbove >= spaceBelow;
    if (openUpward) {
      setPopoverStyle({
        left: `${left}px`,
        bottom: `${Math.round(vh - rect.top + gap)}px`,
        top: "auto",
        width: `${width}px`,
        maxHeight: `${Math.round(Math.min(460, Math.max(220, spaceAbove)))}px`,
      });
    } else {
      setPopoverStyle({
        left: `${left}px`,
        top: `${Math.round(rect.bottom + gap)}px`,
        bottom: "auto",
        width: `${width}px`,
        maxHeight: `${Math.round(Math.min(460, Math.max(220, spaceBelow)))}px`,
      });
    }
  }, []);

  useLayoutEffect(() => {
    if (!open) return;
    updatePopoverPosition();
    window.addEventListener("resize", updatePopoverPosition);
    window.addEventListener("scroll", updatePopoverPosition, true);
    return () => {
      window.removeEventListener("resize", updatePopoverPosition);
      window.removeEventListener("scroll", updatePopoverPosition, true);
    };
  }, [open, updatePopoverPosition]);

  useEffect(() => {
    if (!open) { setFilter(""); setCliFilter(""); setShowUninstalledCli(false); return; }
    setSwitcherTab(engineBinding?.kind === "cli" && !!onEngineBindingChange ? "cli" : "api");
    const closeOutside = (event: PointerEvent) => {
      const target = event.target as Node | null;
      if (!target) return;
      if (!host.current?.contains(target) && !popoverRef.current?.contains(target)) {
        setOpen(false);
      }
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.preventDefault();
        event.stopPropagation();
        setOpen(false);
        trigger.current?.focus({ preventScroll: true });
      }
    };
    document.addEventListener("pointerdown", closeOutside);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("pointerdown", closeOutside);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [open]);

  async function selectModel(id: string, button: HTMLButtonElement) {
    const openedPanel = button.closest(".composer-model-popover");
    if (engineBinding?.kind === "cli" && onEngineBindingChange) {
      setCliSaving(true);
      try {
        await onEngineBindingChange(null);
      } finally {
        setCliSaving(false);
      }
    }
    if (id !== data?.main && !(await choose(id))) return;
    if (openedPanel?.isConnected) {
      setOpen(false);
      trigger.current?.focus({ preventScroll: true });
    }
  }

  async function selectCliEngine(next: EngineBinding, closeAfter = true) {
    if (!onEngineBindingChange || cliSaving) return;
    setCliSaving(true);
    try {
      await onEngineBindingChange(next);
      if (closeAfter) {
        setOpen(false);
        trigger.current?.focus({ preventScroll: true });
      }
    } catch (err) {
      toast({ title: err instanceof Error ? err.message : "切换外部 CLI 引擎失败", tone: "danger", durationMs: 3200 });
    } finally {
      setCliSaving(false);
    }
  }

  function openFromMenu(openPage: () => void) {
    setOpen(false);
    trigger.current?.focus({ preventScroll: true });
    openPage();
  }

  const isCliMode = engineBinding?.kind === "cli";
  const cliMeta = isCliMode ? engineBadgeMeta(engineBinding) : null;
  const activeCliInfo = isCliMode
    ? (cliEngines.data?.engines ?? []).find(e => e.id === engineBinding?.engine)
    : undefined;
  const triggerLabel = isCliMode
    ? (cliMeta?.detailLabel || engineBinding?.engine || "CLI")
    : (shortModelLabel(currentModel) || t("选择模型"));
  const effectiveCeiling = modelInputCeiling(capabilities);
  const compactContext = formatCompactTokens(effectiveCeiling ?? capabilities?.totalContextTokens);
  const hasDeclaredLimits = !!(capabilities?.totalContextTokens || capabilities?.maxInputTokens || capabilities?.maxOutputTokens);
  const budgetClamped = typeof sessionBudget === "number" && sessionBudget > 0
    && typeof effectiveCeiling === "number" && effectiveCeiling > 0
    && sessionBudget > effectiveCeiling;
  const splitUndisclosed = !!capabilities?.totalContextTokens && !capabilities.maxInputTokens && !capabilities.maxOutputTokens;
  const activeBrand = detectModelBrand({
    model: currentModel,
    name: activeProfile?.name ?? effective?.name,
    baseUrl: activeProfile?.base_url ?? effective?.base_url,
    providerName: activeProfile?.provider_name,
  });

  async function resetSessionBudget() {
    if (!onResetSessionBudget || resettingBudget || budgetDisabled) return;
    setResettingBudget(true);
    try {
      await onResetSessionBudget();
      toast({ id: "budget-reset", title: t("已恢复自动会话预算"), tone: "success", durationMs: 2400 });
    } finally {
      setResettingBudget(false);
    }
  }

  function cliAuthBadge(eng: CliEngineInfo): { tone: "authed" | "unauthed" | "installed" | "missing"; text: string } {
    if (!eng.installed) return { tone: "missing", text: "未安装" };
    if (eng.authStatus?.authenticated === true) return { tone: "authed", text: "已登录" };
    if (eng.authStatus?.authenticated === false) return { tone: "unauthed", text: "未登录" };
    return { tone: "installed", text: "可直接对话" };
  }

  const canUseCli = !!onEngineBindingChange && (cliEngines.data?.engines?.length ?? 0) > 0;
  const activeTab: "api" | "cli" = canUseCli ? switcherTab : "api";
  const activeCliQuota = activeCliInfo
    ? ((cliQuotas.data?.engines ?? []).find(e => e.id === activeCliInfo.id)?.quota ?? activeCliInfo.quota)
    : undefined;

  const popoverNode = open && (
    <section
      ref={popoverRef}
      className="composer-model-popover"
      id={panelId}
      style={popoverStyle}
      aria-label={t("L0 默认模型")}
    >
      <header className="composer-model-header">
        <strong>{activeTab === "cli" ? "外部官方 CLI 引擎" : t("切换模型")}</strong>
        <span className="composer-model-header-meta">
          {activeTab === "cli"
            ? (isCliMode ? "本会话生效" : "按会话独立绑定")
            : (compactContext ? t("{capacity} 上下文", { capacity: compactContext }) : t("L0 默认模型"))}
        </span>
      </header>
      {canUseCli && (
        <div className="composer-model-tabs" role="tablist" aria-label="执行引擎类型">
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === "api"}
            onClick={() => setSwitcherTab("api")}
          >
            Modot API
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === "cli"}
            onClick={() => setSwitcherTab("cli")}
          >
            外部 CLI
          </button>
        </div>
      )}

      {activeTab === "cli" ? (() => {
        const allClis = sortCliEnginesForDisplay(cliEngines.data?.engines ?? []);
        const installedClis = allClis.filter(e => e.installed);
        const uninstalledClis = allClis.filter(e => !e.installed);
        const cq = cliFilter.trim().toLocaleLowerCase();
        const matchCli = (eng: CliEngineInfo) =>
          !cq || `${eng.name} ${eng.shortBadge || ""} ${eng.id} ${eng.defaultModel || ""}`.toLocaleLowerCase().includes(cq);
        const filteredInstalled = installedClis.filter(matchCli);
        const filteredUninstalled = uninstalledClis.filter(matchCli);
        const showCliSearch = installedClis.length >= 5 || showUninstalledCli || !!cq;
        const uninstalledOpen = showUninstalledCli || (!!cq && filteredUninstalled.length > 0);
        return (
        <div className="composer-cli-section" role="tabpanel" aria-label="外部官方 CLI 引擎">
          {showCliSearch && (
            <div className="composer-model-search">
              <UiIcon name="search" size="sm" />
              <input
                type="search"
                aria-label="筛选外部 CLI"
                placeholder="搜索 CLI 名称或模型…"
                value={cliFilter}
                onChange={event => setCliFilter(event.target.value)}
              />
            </div>
          )}
          <div className="composer-cli-list">
            {filteredInstalled.length > 0 ? filteredInstalled.map(eng => {
              const selectedCli = isCliMode && engineBinding?.engine === eng.id;
              const auth = cliAuthBadge(eng);
              const badge = engineBadgeMeta({ kind: "cli", engine: eng.id });
              const activeModelLabel = eng.models?.find(m => m.id === (selectedCli ? (engineBinding?.model ?? eng.defaultModel) : eng.defaultModel))?.label
                || eng.defaultModel
                || eng.version
                || "默认模型";
              return (
                <button
                  key={eng.id}
                  type="button"
                  aria-pressed={selectedCli}
                  disabled={cliSaving}
                  title={`${eng.name} · ${eng.authStatus?.detail || eng.version || eng.executablePath}`}
                  onClick={() => {
                    const meta = resolveCliModelEffortMeta(eng, eng.defaultModel);
                    const initEffort = meta.supported && !meta.embedded && eng.defaultEffort && meta.efforts.includes(eng.defaultEffort)
                      ? eng.defaultEffort
                      : "";
                    void selectCliEngine({
                      kind: "cli",
                      engine: eng.id,
                      model: eng.defaultModel || "",
                      effort: initEffort,
                    }, false);
                  }}
                >
                  <span className="sidebar-engine-badge" data-tone={badge.tone}>
                    {eng.shortBadge || eng.id}
                  </span>
                  <span className="composer-model-option-copy">
                    <strong>{eng.name}</strong>
                    <small>{activeModelLabel}</small>
                  </span>
                  <span className="composer-cli-auth-pill" data-auth={auth.tone}>{auth.text}</span>
                  {selectedCli && <span className="composer-model-check"><UiIcon name="check" size="sm" /></span>}
                </button>
              );
            }) : (
              <p className="composer-cli-hint">
                {cq ? "没有匹配的已安装外部 CLI。" : "尚未检测到已安装的外部 CLI，可点击下方「外部 CLI」前往设置。"}
              </p>
            )}
          </div>
          {filteredUninstalled.length > 0 && (
            <div className="composer-cli-uninstalled">
              <button
                type="button"
                className="composer-cli-uninstalled-toggle"
                aria-expanded={uninstalledOpen}
                onClick={() => setShowUninstalledCli(v => !v)}
              >
                <UiIcon name={uninstalledOpen ? "chevron-down" : "chevron-right"} size="sm" />
                <span>未安装 · {filteredUninstalled.length} 个官方 CLI</span>
              </button>
              {uninstalledOpen && (
                <div className="composer-cli-uninstalled-grid">
                  {filteredUninstalled.map(eng => (
                    <button
                      key={eng.id}
                      type="button"
                      className="composer-cli-uninstalled-chip"
                      title={`${eng.name}：未安装（点击前往设置查看安装说明或配置路径）`}
                      onClick={() => {
                        if (onOpenCliSettings) openFromMenu(onOpenCliSettings);
                      }}
                    >
                      <span>{eng.shortBadge || eng.id}</span>
                    </button>
                  ))}
                </div>
              )}
            </div>
          )}
          {isCliMode && activeCliInfo ? (() => {
            const activeCliModel = engineBinding?.model ?? activeCliInfo.defaultModel ?? "";
            const effortMeta = resolveCliModelEffortMeta(activeCliInfo, activeCliModel);
            const curEffort = engineBinding?.effort !== undefined ? engineBinding.effort : (activeCliInfo.defaultEffort || "");
            const validCurEffort = effortMeta.efforts.includes(curEffort) ? curEffort : "";
            return (
              <>
                <div className="composer-cli-controls" data-single={!effortMeta.supported ? "true" : undefined}>
                  {activeCliInfo.models?.length > 0 && (
                    <label>
                      <span>CLI 模型</span>
                      <select
                        disabled={cliSaving}
                        value={activeCliModel}
                        onChange={e => {
                          const nextModel = e.currentTarget.value;
                          const nextMeta = resolveCliModelEffortMeta(activeCliInfo, nextModel);
                          const nextEffort = !nextMeta.embedded && curEffort && nextMeta.efforts.includes(curEffort) ? curEffort : "";
                          void selectCliEngine({
                            kind: "cli",
                            engine: activeCliInfo.id,
                            model: nextModel,
                            effort: nextEffort,
                            ...(engineBinding?.engine === activeCliInfo.id && engineBinding?.externalSessionId ? { externalSessionId: engineBinding.externalSessionId } : {}),
                          }, false);
                        }}
                      >
                        {activeCliInfo.models.map(m => (
                          <option key={m.id || "__default"} value={m.id}>{m.label}</option>
                        ))}
                      </select>
                    </label>
                  )}
                  {effortMeta.supported && (
                    <label>
                      <span>推理强度</span>
                      {effortMeta.embedded ? (
                        <select
                          disabled={cliSaving}
                          value={effortMeta.embeddedEffort}
                          onChange={e => {
                            const nextSlug = effortMeta.tierMap[e.currentTarget.value];
                            if (!nextSlug) return;
                            void selectCliEngine({
                              kind: "cli",
                              engine: activeCliInfo.id,
                              model: nextSlug,
                              effort: "",
                              ...(engineBinding?.engine === activeCliInfo.id && engineBinding?.externalSessionId ? { externalSessionId: engineBinding.externalSessionId } : {}),
                            }, false);
                          }}
                        >
                          {effortMeta.efforts.map(ef => (
                            <option key={ef} value={ef}>{ef}</option>
                          ))}
                        </select>
                      ) : (
                        <select
                          disabled={cliSaving}
                          value={validCurEffort}
                          onChange={e => void selectCliEngine({
                            kind: "cli",
                            engine: activeCliInfo.id,
                            model: activeCliModel,
                            effort: e.currentTarget.value,
                            ...(engineBinding?.engine === activeCliInfo.id && engineBinding?.externalSessionId ? { externalSessionId: engineBinding.externalSessionId } : {}),
                          }, false)}
                        >
                          <option value="">
                            {effortMeta.defaultEffort ? `跟随默认（${effortMeta.defaultEffort}）` : "跟随默认"}
                          </option>
                          {effortMeta.efforts.map(ef => (
                            <option key={ef} value={ef} title={effortMeta.descriptions[ef] || ""}>
                              {ef}
                            </option>
                          ))}
                        </select>
                      )}
                    </label>
                  )}
                </div>
                {!effortMeta.supported && effortMeta.hint && (
                  <p className="composer-cli-hint">{effortMeta.hint}</p>
                )}
                {(activeCliQuota || (cliQuotas.isPending && (activeCliInfo.supportsQuotaJson || activeCliInfo.id === "agy" || activeCliInfo.id === "codex" || activeCliInfo.id === "grok"))) && (
                  <CliQuotaCard quota={activeCliQuota} compact loading={cliQuotas.isPending} />
                )}
              </>
            );
          })() : (
            <p className="composer-cli-hint">
              点击上方已安装的官方 CLI 即可绑定到本会话；绑定后可在此直接切换 CLI 模型与推理强度。
            </p>
          )}
        </div>
        );
      })() : (
        <div className="composer-model-body" role="tabpanel" aria-label="Modot API 模型">
          {profiles.length >= 5 && (
            <div className="composer-model-search">
              <UiIcon name="search" size="sm" />
              <input
                type="search"
                aria-label={t("筛选模型")}
                placeholder={t("搜索模型或厂商…")}
                value={filter}
                onChange={event => setFilter(event.currentTarget.value)}
              />
            </div>
          )}
          {models.isPending ? <p role="status">{t("正在读取模型配置…")}</p> : <>
            <div className="composer-model-options" role="group" aria-label={t("已保存连接")} aria-busy={pending === "select"}>
              {!filter.trim() && (
                <button type="button" aria-pressed={!isCliMode && data?.main === ""} disabled={!canSelect} onClick={event => void selectModel("", event.currentTarget)}>
                  <ModelBrandIcon model={!data?.main ? currentModel : undefined} baseUrl={!data?.main ? effective?.base_url : undefined} size="md" />
                  <span className="composer-model-option-copy">
                    <strong>{t("环境配置")}</strong>
                    {!data?.main && currentModel && <small>{shortModelLabel(currentModel)}</small>}
                  </span>
                  {!isCliMode && data?.main === "" && <span className="composer-model-check"><UiIcon name="check" size="sm" /></span>}
                </button>
              )}
              {filteredProfiles.map(profile => {
                const selected = !isCliMode && data?.main === profile.id;
                const brand = detectModelBrand({ model: profile.model, name: profile.name, baseUrl: profile.base_url, providerName: profile.provider_name });
                const cleanModel = shortModelLabel(profile.model);
                const cleanName = shortModelLabel(profile.name);
                const subtitle = cleanModel && cleanModel.toLowerCase() !== cleanName.toLowerCase()
                  ? cleanModel
                  : (profile.provider_name || (brand !== "generic" ? modelBrandLabel(brand) : ""));
                return (
                  <button
                    key={profile.id}
                    type="button"
                    data-profile-id={profile.id}
                    aria-pressed={selected}
                    disabled={!canSelect}
                    onClick={event => void selectModel(profile.id, event.currentTarget)}
                  >
                    <ModelBrandIcon brand={brand} size="md" />
                    <span className="composer-model-option-copy">
                      <strong>{cleanName || profile.name}</strong>
                      {subtitle && <small>{subtitle}</small>}
                    </span>
                    {selected && <span className="composer-model-check"><UiIcon name="check" size="sm" /></span>}
                  </button>
                );
              })}
              {!!filter.trim() && !filteredProfiles.length && (
                <p className="composer-add-status" role="status">{t("没有匹配的模型。")}</p>
              )}
            </div>

            {currentModel && efforts.length > 0 && (
              <div className="composer-model-effort" aria-label={t("思考档")}>
                <span className="composer-model-effort-label">{t("思考档")}</span>
                <div className="composer-model-effort-pills" role="group" aria-label={t("思考档")}>
                  <button
                    type="button"
                    data-model-reasoning-option=""
                    aria-pressed={effort === ""}
                    disabled={!canSelect || environmentEffort}
                    title={defaultEffort ? t("端点默认（{effort}）", { effort: defaultEffort }) : t("端点默认")}
                    onClick={() => void chooseReasoning(profileId, "")}
                  >
                    {defaultEffort ? t("默认·{effort}", { effort: defaultEffort }) : t("默认")}
                  </button>
                  {effective?.adaptiveReasoning && (
                    <button
                      type="button"
                      data-model-reasoning-option="adaptive"
                      aria-pressed={effort === "adaptive"}
                      disabled={!canSelect || environmentEffort}
                      title={adaptiveHint}
                      onClick={() => void chooseReasoning(profileId, "adaptive")}
                    >
                      {t("自动")}
                    </button>
                  )}
                  {efforts.map(value => (
                    <button
                      key={value}
                      type="button"
                      data-model-reasoning-option={value}
                      aria-pressed={effort === value}
                      disabled={!canSelect || environmentEffort}
                      onClick={() => void chooseReasoning(profileId, value)}
                    >
                      {value}
                    </button>
                  ))}
                </div>
              </div>
            )}

            {effort === "adaptive" && !environmentEffort && <small role="status">{adaptiveHint}</small>}

            {currentModel && (
              <details className="composer-model-details">
                <summary>
                  <UiIcon name="chevron-right" size="sm" className="composer-model-details-chevron" />
                  <span>{t("参数与能力诊断")}</span>
                  {budgetClamped
                    ? <span className="composer-model-details-summary is-clamped">{t("预算已收紧")}</span>
                    : compactContext && <span className="composer-model-details-summary">{compactContext}</span>}
                </summary>
                <div className="composer-model-details-body">
                  <section className="composer-model-capabilities" aria-label={t("模型能力")}>
                    <dl>
                      {capabilities?.totalContextTokens ? (
                        <><dt>{t("总上下文窗口")}</dt><dd data-model-limit="totalContextTokens">{formatLimit(capabilities.totalContextTokens)}</dd></>
                      ) : !hasDeclaredLimits ? (
                        <><dt>{t("模型窗口")}</dt><dd data-model-limit="totalContextTokens">{effective?.capabilityDiscovery ? t("未探测") : t("端点未提供")}</dd></>
                      ) : null}
                      {capabilities?.maxInputTokens ? (
                        <><dt>{t("最大输入")}</dt><dd data-model-limit="maxInputTokens">{formatLimit(capabilities.maxInputTokens)}</dd></>
                      ) : null}
                      {capabilities?.maxOutputTokens ? (
                        <><dt>{t("最大输出")}</dt><dd data-model-limit="maxOutputTokens">{formatLimit(capabilities.maxOutputTokens)}</dd></>
                      ) : null}
                      <dt>{t("会话预算")}</dt>
                      <dd
                        data-model-limit="sessionBudget"
                        data-budget-clamped={budgetClamped ? "true" : undefined}
                        title={budgetClamped ? t("原设为 {raw}，实际运行按当前模型上限收紧", { raw: formatLimit(sessionBudget) }) : undefined}
                      >
                        {sessionBudget === 0
                          ? (effectiveCeiling ? t("自动（{limit}）", { limit: formatCompactTokens(Math.min(effectiveCeiling, 256 * 1024)) }) : t("自动"))
                          : budgetClamped
                            ? <span className="composer-model-limit-clamped">{formatLimit(effectiveCeiling)}<span className="composer-model-limit-badge">{t("按模型收紧")}</span></span>
                            : formatLimit(sessionBudget)}
                      </dd>
                    </dl>
                    {budgetClamped && (
                      <div className="composer-model-budget-note" role="status">
                        <small>{t("原预算 {raw} 超出当前模型上限，运行时将自动收紧至 {effective}。", { raw: formatLimit(sessionBudget), effective: formatLimit(effectiveCeiling) })}</small>
                        {onResetSessionBudget && (
                          <button
                            type="button"
                            className="composer-model-budget-reset"
                            data-reset-session-budget
                            disabled={budgetDisabled || resettingBudget}
                            onClick={() => void resetSessionBudget()}
                          >
                            {t("恢复自动")}
                          </button>
                        )}
                      </div>
                    )}
                    {splitUndisclosed && <small>{t("输入/输出拆分上限由端点按总窗口动态分配。")}</small>}
                    {environmentEffort && <small>{t("思考档由环境配置覆盖。")}</small>}
                    {effective?.capabilityDiscovery && !efforts.length && (
                      <small>{capabilities ? t("端点未列出可选思考档。") : t("尚未探测模型能力。")}</small>
                    )}
                    {probeNotice && probeNotice.profileId === profileId && (
                      <small role="status">{probeNotice.message}</small>
                    )}
                  </section>
                  {(effective?.capabilityDiscovery || onRequestDetails) && (
                    <div className="composer-model-details-actions">
                      {effective?.capabilityDiscovery && (
                        <button type="button" data-probe-capabilities disabled={!canSelect} onClick={() => void discover(profileId)}>
                          <UiIcon name="reload" size="sm" />{t("探测模型能力")}
                        </button>
                      )}
                      {onRequestDetails && (
                        <button type="button" data-open-request-parameters onClick={() => openFromMenu(onRequestDetails)}>
                          <UiIcon name="info" size="sm" />{t("查看实际请求参数")}
                        </button>
                      )}
                    </div>
                  )}
                </div>
              </details>
            )}

            {pendingMessage && <small role="status">{pendingMessage}</small>}
            {error && <p role="alert">{error}</p>}
            {(models.error || data?.error) && <p role="alert">{t("暂时无法读取当前模型配置。")}</p>}
            {(error || models.error || data?.error) && <button type="button" disabled={models.isFetching}
              onClick={() => void refresh()}>{t("刷新当前选择")}</button>}
          </>}
        </div>
      )}

      <footer className="composer-model-footer">
        <button type="button" className="composer-model-settings" onClick={() => openFromMenu(onSettings)}>
          <UiIcon name="settings" size="sm" />
          <span>{t("管理模型")}</span>
        </button>
        {onOpenCliSettings && (
          <button type="button" className="composer-model-settings" onClick={() => openFromMenu(onOpenCliSettings)}>
            <UiIcon name="terminal" size="sm" />
            <span>外部 CLI</span>
          </button>
        )}
      </footer>
    </section>
  );

  return <div className="composer-model" ref={host}>
    <button ref={trigger} id="mset" className="mset" type="button" aria-label={t("选择模型")}
      title={isCliMode ? `外部官方 CLI · ${triggerLabel}` : currentModel ? `${t("L0 默认模型")} · ${currentModel}` : t("选择 L0 默认模型")}
      aria-expanded={open} aria-controls={panelId} onClick={() => setOpen(!open)}>
      {isCliMode
        ? <span className="composer-cli-dot" data-tone={cliMeta?.tone} aria-hidden="true" />
        : currentModel && <ModelBrandIcon brand={activeBrand} size="sm" />}
      <b>{triggerLabel}</b>
      <UiIcon name="chevron-down" size="sm" />
    </button>
    {popoverNode && (typeof document !== "undefined" ? createPortal(popoverNode, document.body) : popoverNode)}
  </div>;
}
