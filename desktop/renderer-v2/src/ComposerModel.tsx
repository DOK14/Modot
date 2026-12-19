// 让会话输入区展示带品牌图标的精简模型切换器，并将低频能力诊断折叠以减少操作阻尼。
// 主要引用方包括 `AgentHome.tsx`。
import { useUiLanguage } from "./UiLanguage";
import { useEffect, useId, useMemo, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { api } from "./client";
import { UiIcon } from "./UiIcon";
import { useToast } from "./ui";
import { ModelBrandIcon, detectModelBrand, modelBrandLabel, shortModelLabel } from "./ModelBrandIcon";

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

export function ComposerModel({ control, sessionBudget, budgetDisabled, onResetSessionBudget, onSettings, onRequestDetails }: {
  control: ReturnType<typeof useComposerModel>;
  sessionBudget?: number;
  budgetDisabled?: boolean;
  onResetSessionBudget?: () => Promise<unknown> | void;
  onSettings: () => void;
  onRequestDetails?: () => void;
}) {
  const { t, locale } = useUiLanguage();
  const { toast } = useToast();
  const { models, canSelect, pending, pendingMessage, probeNotice, error, choose, chooseReasoning, discover, refresh } = control;
  const [open, setOpen] = useState(false);
  const [filter, setFilter] = useState("");
  const [resettingBudget, setResettingBudget] = useState(false);
  const host = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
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

  useEffect(() => {
    if (!open) { setFilter(""); return; }
    const closeOutside = (event: PointerEvent) => {
      if (!host.current?.contains(event.target as Node)) setOpen(false);
    };
    document.addEventListener("pointerdown", closeOutside);
    return () => document.removeEventListener("pointerdown", closeOutside);
  }, [open]);

  async function selectModel(id: string, button: HTMLButtonElement) {
    const openedPanel = button.closest(".composer-model-popover");
    if (id !== data?.main && !(await choose(id))) return;
    if (openedPanel?.isConnected) {
      setOpen(false);
      trigger.current?.focus({ preventScroll: true });
    }
  }

  function openFromMenu(openPage: () => void) {
    setOpen(false);
    trigger.current?.focus({ preventScroll: true });
    openPage();
  }

  const triggerLabel = shortModelLabel(currentModel) || t("选择模型");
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

  return <div className="composer-model" ref={host} onBlur={event => {
    if (event.relatedTarget && !event.currentTarget.contains(event.relatedTarget)) setOpen(false);
  }} onKeyDown={event => {
    if (open && event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      setOpen(false);
      trigger.current?.focus();
    }
  }}>
    <button ref={trigger} id="mset" className="mset" type="button" aria-label={t("选择模型")}
      title={currentModel ? `${t("L0 默认模型")} · ${currentModel}` : t("选择 L0 默认模型")}
      aria-expanded={open} aria-controls={panelId} onClick={() => setOpen(!open)}>
      {currentModel && <ModelBrandIcon brand={activeBrand} size="sm" />}
      <b>{triggerLabel}</b>
      <UiIcon name="chevron-down" size="sm" />
    </button>
    {open && <section className="composer-model-popover" id={panelId} aria-label={t("L0 默认模型")}>
      <header className="composer-model-header">
        <strong>{t("切换模型")}</strong>
        <span className="composer-model-header-meta">
          {compactContext ? t("{capacity} 上下文", { capacity: compactContext }) : t("L0 默认模型")}
        </span>
      </header>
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
            <button type="button" aria-pressed={data?.main === ""} disabled={!canSelect} onClick={event => void selectModel("", event.currentTarget)}>
              <ModelBrandIcon model={!data?.main ? currentModel : undefined} baseUrl={!data?.main ? effective?.base_url : undefined} size="md" />
              <span className="composer-model-option-copy">
                <strong>{t("环境配置")}</strong>
                {!data?.main && currentModel && <small>{shortModelLabel(currentModel)}</small>}
              </span>
              {data?.main === "" && <span className="composer-model-check"><UiIcon name="check" size="sm" /></span>}
            </button>
          )}
          {filteredProfiles.map(profile => {
            const selected = data?.main === profile.id;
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
      <footer className="composer-model-footer">
        <button type="button" className="composer-model-settings" onClick={() => openFromMenu(onSettings)}>
          <UiIcon name="settings" size="sm" />
          <span>{t("管理模型")}</span>
        </button>
      </footer>
    </section>}
  </div>;
}
