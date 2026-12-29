// M7-2 首启引导向导（4 步）：探测已装 CLI -> 一键登录 -> 选择默认引擎与权限档 -> 跑示例任务。

import { useEffect, useReducer, useRef, useState } from "react";
import { Dialog } from "./Dialog";
import { UiIcon } from "./UiIcon";
import { useUiLanguage } from "./UiLanguage";
import { permissionOptions } from "./ComposerPermissions";
import type {
  OnboardingCompleteRequest,
  OnboardingEngineStatus,
  OnboardingStarterTask,
  OnboardingStatusResponse,
} from "./client";
import {
  ONBOARDING_STEPS,
  canAdvanceOnboardingStep,
  createInitialOnboardingState,
  onboardingWizardReducer,
  pickRecommendedEngine,
  type OnboardingStepIndex,
  type OnboardingWizardAction,
  type OnboardingWizardState,
} from "./onboardingWizardState";
import "./voice-and-onboarding.css";

export {
  ONBOARDING_STEPS,
  canAdvanceOnboardingStep,
  createInitialOnboardingState,
  onboardingWizardReducer,
  pickRecommendedEngine,
  type OnboardingStepIndex,
  type OnboardingWizardAction,
  type OnboardingWizardState,
};

export type FirstRunOnboardingModalProps = {
  open: boolean;
  status: OnboardingStatusResponse | null;
  refreshing?: boolean;
  onRefresh: () => Promise<void>;
  onLoginEngine: (engineId: string) => Promise<{ ok: boolean; notice?: string; error?: string }>;
  onComplete: (payload: OnboardingCompleteRequest, launch?: { prompt: string; autoSend: boolean }) => Promise<void>;
  onSkip: () => Promise<void>;
};

export function FirstRunOnboardingModal({
  open,
  status,
  refreshing = false,
  onRefresh,
  onLoginEngine,
  onComplete,
  onSkip,
}: FirstRunOnboardingModalProps) {
  const { t, locale } = useUiLanguage();
  const [wizard, dispatch] = useReducer(onboardingWizardReducer, status, createInitialOnboardingState);
  const [loginBusyId, setLoginBusyId] = useState("");
  const [loginNotice, setLoginNotice] = useState<{ text: string; tone: "info" | "danger" } | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [submitError, setSubmitError] = useState("");
  const initializedRef = useRef(false);

  useEffect(() => {
    if (!open) {
      initializedRef.current = false;
      setLoginNotice(null);
      setSubmitError("");
      return;
    }
    if (status && !initializedRef.current) {
      initializedRef.current = true;
      const init = createInitialOnboardingState(status);
      dispatch({
        type: "syncDefaults",
        engine: init.selectedEngine,
        mode: init.selectedPermissionMode,
        starterId: init.selectedStarterId,
      });
    }
  }, [open, status]);

  if (!open) return null;

  const engines = status?.engines ?? [];
  const installedEngines = engines.filter(e => e.installed);
  const needsLoginEngines = engines.filter(e => e.status === "needs_login");
  const loginCandidates = needsLoginEngines.length > 0 ? needsLoginEngines : installedEngines;
  const starterTasks: OnboardingStarterTask[] = status?.starterTasks ?? [];
  const stepLabels = [t("探测 CLI"), t("一键登录"), t("引擎与权限"), t("示例任务")] as const;
  const canNext = canAdvanceOnboardingStep(wizard);

  const statusPill = (eng: OnboardingEngineStatus) => {
    if (eng.status === "ready") return { tone: "ready", label: t("已就绪") };
    if (eng.status === "needs_login") return { tone: "needs_login", label: t("需登录") };
    if (eng.status === "installed") return { tone: "installed", label: t("已安装") };
    return { tone: "none", label: t("未安装") };
  };

  async function handleLogin(eng: OnboardingEngineStatus) {
    setLoginBusyId(eng.id);
    setLoginNotice(null);
    try {
      const res = await onLoginEngine(eng.id);
      setLoginNotice(res.ok
        ? { tone: "info", text: res.notice || t("已拉起 {name} 官方登录流程，完成后点击「核对状态」刷新。", { name: eng.name }) }
        : { tone: "danger", text: t("拉起 {name} 登录失败：{reason}", { name: eng.name, reason: res.error || "unknown" }) });
    } catch (err) {
      setLoginNotice({ tone: "danger", text: t("拉起 {name} 登录失败：{reason}", { name: eng.name, reason: err instanceof Error ? err.message : String(err) }) });
    } finally {
      setLoginBusyId("");
    }
  }

  async function finish(launch?: { prompt: string; autoSend: boolean }) {
    if (submitting || !canNext) return;
    setSubmitting(true);
    setSubmitError("");
    try {
      await onComplete(
        {
          completed: true,
          skipped: false,
          selectedEngine: wizard.selectedEngine,
          selectedPermissionMode: wizard.selectedPermissionMode,
          confirmFullAccess: wizard.selectedPermissionMode === "full" && wizard.confirmFullAccess,
        },
        launch,
      );
    } catch (err) {
      setSubmitError(err instanceof Error ? err.message : t("无法保存引导设置，请重试。"));
    } finally {
      setSubmitting(false);
    }
  }

  async function handleSkip() {
    if (submitting) return;
    setSubmitting(true);
    setSubmitError("");
    try {
      await onSkip();
    } catch (err) {
      setSubmitError(err instanceof Error ? err.message : t("无法保存引导设置，请重试。"));
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <div className="onboarding-backdrop" data-onboarding-modal="true" onClick={() => void handleSkip()}>
      <Dialog className="onboarding-dialog" label={t("欢迎使用 Modot")} onClose={() => void handleSkip()}>
        <header className="onboarding-header">
          <div className="onboarding-header-copy">
            <h2>{t("欢迎使用 Modot")}</h2>
            <p>{t("4 步完成环境检测、引擎配置与首个任务")}</p>
          </div>
          <button type="button" className="onboarding-skip-btn" data-onboarding-skip="true" disabled={submitting} onClick={() => void handleSkip()}>
            {t("跳过引导")}
          </button>
        </header>

        <nav className="onboarding-stepper" aria-label={t("快速上手引导")}>
          {stepLabels.map((label, idx) => (
            <button
              key={ONBOARDING_STEPS[idx]}
              type="button"
              className="onboarding-step-btn"
              data-onboarding-step={idx}
              data-active={wizard.step === idx ? "true" : undefined}
              data-done={wizard.step > idx ? "true" : undefined}
              aria-current={wizard.step === idx ? "step" : undefined}
              onClick={() => dispatch({ type: "goTo", step: idx as OnboardingStepIndex })}
            >
              <span className="onboarding-step-index">{idx + 1}</span>
              <span>{label}</span>
            </button>
          ))}
        </nav>

        <div className="onboarding-body" data-onboarding-panel={ONBOARDING_STEPS[wizard.step]}>
          {wizard.step === 0 && (
            <>
              <div className="onboarding-section-head">
                <h3>{t("已探测本机外部 CLI 引擎")}</h3>
                <button type="button" className="onboarding-refresh-btn" data-onboarding-refresh="true" disabled={refreshing} onClick={() => void onRefresh()}>
                  <UiIcon name="reload" size="sm" /><span>{refreshing ? t("正在探测…") : t("刷新检测")}</span>
                </button>
              </div>
              <p className="onboarding-section-sub">
                {t("已就绪 {ready} · 需登录 {login} · 共探测 {total} 个引擎", { ready: status?.readyCount ?? 0, login: status?.needsLoginCount ?? 0, total: engines.length })}
              </p>
              <div className="onboarding-list">
                <div className="onboarding-row">
                  <div className="onboarding-row-copy">
                    <div className="onboarding-row-title">
                      <span>{t("Modot 内置 API")}</span>
                      <span className="onboarding-pill" data-tone={status?.hasApiModel ? "ready" : "none"}>{status?.hasApiModel ? t("已就绪") : t("未安装")}</span>
                    </div>
                    <span className="onboarding-row-meta">
                      {status?.hasApiModel ? t("已配置模型：{model}", { model: status.mainApiModel }) : t("暂未配置 API Key，可稍后在设置中连接或直接使用外部 CLI")}
                    </span>
                  </div>
                </div>
                {engines.map(eng => {
                  const pill = statusPill(eng);
                  return (
                    <div className="onboarding-row" key={eng.id} data-engine-id={eng.id} data-engine-status={eng.status}>
                      <div className="onboarding-row-copy">
                        <div className="onboarding-row-title">
                          <span>{eng.name}</span>
                          <span className="onboarding-pill" data-tone={pill.tone}>{pill.label}</span>
                        </div>
                        <span className="onboarding-row-meta">
                          {eng.installed ? [eng.version, eng.authDetail || eng.defaultModel].filter(Boolean).join(" · ") : (eng.installHint || eng.vendor || "")}
                        </span>
                      </div>
                    </div>
                  );
                })}
              </div>
            </>
          )}

          {wizard.step === 1 && (
            <>
              <div className="onboarding-section-head">
                <h3>{t("登录已安装的外部 CLI")}</h3>
                <button type="button" className="onboarding-refresh-btn" data-onboarding-refresh="true" disabled={refreshing} onClick={() => void onRefresh()}>
                  <UiIcon name="reload" size="sm" /><span>{refreshing ? t("正在探测…") : t("核对状态")}</span>
                </button>
              </div>
              <p className="onboarding-section-sub">{t("点击下方按钮会拉起对应官方 CLI 的本地登录流程；完成后会自动或手动回查登录状态。")}</p>
              {loginNotice && <p className="onboarding-notice" data-tone={loginNotice.tone} role="status">{loginNotice.text}</p>}
              {loginCandidates.length === 0 ? (
                <p className="onboarding-notice" role="status">{t("尚未探测到已安装的外部 CLI。你可以直接跳过此步使用内置 API，或稍后在设置中安装外部 CLI。")}</p>
              ) : (
                <>
                  {needsLoginEngines.length === 0 && <p className="onboarding-notice" role="status">{t("所有已安装 CLI 均已就绪，或可直接使用 Modot 内置 API。")}</p>}
                  <div className="onboarding-list">
                    {loginCandidates.map(eng => {
                      const pill = statusPill(eng);
                      return (
                        <div className="onboarding-row" key={eng.id} data-login-engine={eng.id}>
                          <div className="onboarding-row-copy">
                            <div className="onboarding-row-title">
                              <span>{eng.name}</span>
                              <span className="onboarding-pill" data-tone={pill.tone}>{pill.label}</span>
                            </div>
                            <span className="onboarding-row-meta">{eng.authDetail || eng.version || eng.vendor || ""}</span>
                          </div>
                          <button type="button" className="onboarding-btn" data-login-trigger={eng.id} disabled={loginBusyId === eng.id} onClick={() => void handleLogin(eng)}>
                            {loginBusyId === eng.id ? t("正在拉起登录…") : t("一键登录")}
                          </button>
                        </div>
                      );
                    })}
                  </div>
                </>
              )}
            </>
          )}

          {wizard.step === 2 && (
            <>
              <div>
                <div className="onboarding-section-head"><h3>{t("选择默认执行引擎")}</h3></div>
                <p className="onboarding-section-sub">{t("新建对话时将优先使用这里选定的引擎，之后随时可在输入框切换。")}</p>
              </div>
              <div className="onboarding-choice-grid" role="radiogroup" aria-label={t("选择默认执行引擎")}>
                <button
                  type="button" role="radio" className="onboarding-choice-card" data-engine-choice="api"
                  aria-checked={wizard.selectedEngine.kind === "api"} data-selected={wizard.selectedEngine.kind === "api" ? "true" : undefined}
                  onClick={() => dispatch({ type: "selectEngine", engine: { kind: "api", engine: "modot", ...(status?.mainApiModel ? { model: status.mainApiModel } : {}) } })}
                >
                  <strong>{t("Modot 内置 API")}</strong>
                  <small>{status?.hasApiModel ? status.mainApiModel : t("暂未配置 API Key，可稍后在设置中连接或直接使用外部 CLI")}</small>
                </button>
                {installedEngines.map(eng => {
                  const selected = wizard.selectedEngine.kind === "cli" && wizard.selectedEngine.engine === eng.id;
                  const pill = statusPill(eng);
                  return (
                    <button
                      key={eng.id} type="button" role="radio" className="onboarding-choice-card" data-engine-choice={eng.id}
                      aria-checked={selected} data-selected={selected ? "true" : undefined}
                      onClick={() => dispatch({ type: "selectEngine", engine: { kind: "cli", engine: eng.id, ...(eng.defaultModel ? { model: eng.defaultModel } : {}), ...(eng.defaultEffort ? { effort: eng.defaultEffort } : {}) } })}
                    >
                      <div className="onboarding-row-title"><strong>{eng.name}</strong><span className="onboarding-pill" data-tone={pill.tone}>{pill.label}</span></div>
                      <small>{eng.defaultModel || eng.version || eng.vendor || ""}</small>
                    </button>
                  );
                })}
              </div>

              <div className="onboarding-section-head"><h3>{t("选择默认权限档位")}</h3></div>
              <div className="onboarding-perm-list" role="radiogroup" aria-label={t("选择默认权限档位")}>
                {permissionOptions.map(([mode, name, desc]) => (
                  <button
                    key={mode} type="button" role="radio" className="onboarding-choice-card" data-perm-choice={mode}
                    aria-checked={wizard.selectedPermissionMode === mode} data-selected={wizard.selectedPermissionMode === mode ? "true" : undefined}
                    onClick={() => dispatch({ type: "selectPermission", mode })}
                  >
                    <div className="onboarding-row-title">
                      <strong>{t(name)}</strong>
                      {mode === "auto" && <span className="onboarding-pill" data-tone="recommended">{t("推荐")}</span>}
                    </div>
                    <small>{t(desc)}</small>
                  </button>
                ))}
              </div>
              {wizard.selectedPermissionMode === "full" && (
                <label className="onboarding-full-confirm">
                  <input type="checkbox" data-full-access-confirm="true" checked={wizard.confirmFullAccess} onChange={e => dispatch({ type: "setConfirmFullAccess", confirmed: e.target.checked })} />
                  <span>{t("我已了解完全访问权限的风险（仍受底线防护），确认开启")}</span>
                </label>
              )}
            </>
          )}

          {wizard.step === 3 && (
            <>
              <div>
                <div className="onboarding-section-head"><h3>{t("请选择一个开箱即用的示例任务")}</h3></div>
                <p className="onboarding-section-sub">{t("点击「一键运行」将保存以上设置并立刻启动首个任务，3 分钟内体验完整工作流。")}</p>
              </div>
              <div className="onboarding-starter-grid">
                {starterTasks.map(task => {
                  const title = locale === "en" ? task.titleEn : task.titleZh;
                  const summary = locale === "en" ? task.summaryEn : task.summaryZh;
                  const prompt = locale === "en" ? task.promptEn : task.promptZh;
                  return (
                    <div className="onboarding-starter-card" key={task.id} data-starter-task={task.id}>
                      <div className="onboarding-row-copy">
                        <div className="onboarding-row-title"><span>{title}</span></div>
                        <span className="onboarding-row-meta">{summary}</span>
                      </div>
                      <div className="onboarding-starter-actions">
                        <button type="button" className="onboarding-btn" data-starter-fill={task.id} disabled={submitting} onClick={() => void finish({ prompt, autoSend: false })}>
                          {t("填入输入框")}
                        </button>
                        <button type="button" className="onboarding-btn onboarding-btn-primary" data-starter-run={task.id} disabled={submitting} onClick={() => void finish({ prompt, autoSend: true })}>
                          <UiIcon name="play" size="sm" /><span>{t("一键运行")}</span>
                        </button>
                      </div>
                    </div>
                  );
                })}
              </div>
            </>
          )}

          {submitError && <p className="onboarding-notice" data-tone="danger" role="alert">{submitError}</p>}
        </div>

        <footer className="onboarding-footer">
          <span className="onboarding-row-meta">{t("步骤 {step} / {total}", { step: wizard.step + 1, total: 4 })}</span>
          <div className="onboarding-footer-actions">
            {wizard.step > 0 && (
              <button type="button" className="onboarding-btn" data-onboarding-prev="true" disabled={submitting} onClick={() => dispatch({ type: "prev" })}>{t("上一步")}</button>
            )}
            {wizard.step < 3 ? (
              <button type="button" className="onboarding-btn onboarding-btn-primary" data-onboarding-next="true" disabled={submitting || !canNext} onClick={() => dispatch({ type: "next" })}>
                {wizard.step === 1 && needsLoginEngines.length > 0 ? t("跳过登录，使用已就绪引擎") : t("下一步")}
              </button>
            ) : (
              <button type="button" className="onboarding-btn onboarding-btn-primary" data-onboarding-finish="true" disabled={submitting} onClick={() => void finish()}>
                {submitting ? t("正在保存设置…") : t("完成并进入工作台")}
              </button>
            )}
          </div>
        </footer>
      </Dialog>
    </div>
  );
}
