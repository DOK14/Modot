// Pure 4-step state machine for M7-2 First-Run Onboarding Wizard.
import type { PermissionMode } from "./ComposerPermissions";
import type {
  OnboardingEngineChoice,
  OnboardingEngineStatus,
  OnboardingStatusResponse,
} from "./client";

export const ONBOARDING_STEPS = ["detect", "login", "preferences", "starter"] as const;
export type OnboardingStepIndex = 0 | 1 | 2 | 3;

export type OnboardingWizardState = {
  step: OnboardingStepIndex;
  selectedEngine: OnboardingEngineChoice;
  selectedPermissionMode: PermissionMode;
  confirmFullAccess: boolean;
  selectedStarterId: string;
};

export type OnboardingWizardAction =
  | { type: "next" }
  | { type: "prev" }
  | { type: "goTo"; step: OnboardingStepIndex }
  | { type: "selectEngine"; engine: OnboardingEngineChoice }
  | { type: "selectPermission"; mode: PermissionMode }
  | { type: "setConfirmFullAccess"; confirmed: boolean }
  | { type: "selectStarter"; id: string }
  | { type: "syncDefaults"; engine: OnboardingEngineChoice; mode: PermissionMode; starterId: string };

export function pickRecommendedEngine(
  engines: readonly OnboardingEngineStatus[],
  hasApiModel: boolean,
  currentDefault?: OnboardingEngineChoice | null,
): OnboardingEngineChoice {
  if (currentDefault?.engine) return currentDefault;
  const readyCli = engines.find(e => e.status === "ready");
  if (readyCli) {
    return {
      kind: "cli",
      engine: readyCli.id,
      ...(readyCli.defaultModel ? { model: readyCli.defaultModel } : {}),
      ...(readyCli.defaultEffort ? { effort: readyCli.defaultEffort } : {}),
    };
  }
  if (hasApiModel) return { kind: "api", engine: "modot" };
  const installedCli = engines.find(e => e.installed);
  if (installedCli) {
    return {
      kind: "cli",
      engine: installedCli.id,
      ...(installedCli.defaultModel ? { model: installedCli.defaultModel } : {}),
      ...(installedCli.defaultEffort ? { effort: installedCli.defaultEffort } : {}),
    };
  }
  return { kind: "api", engine: "modot" };
}

export function createInitialOnboardingState(status?: OnboardingStatusResponse | null): OnboardingWizardState {
  const mode = status?.selectedPermissionMode || status?.permissionMode || "ask";
  const safeMode: PermissionMode = mode === "auto" || mode === "full" ? mode : "ask";
  const engine = pickRecommendedEngine(
    status?.engines ?? [],
    Boolean(status?.hasApiModel),
    status?.selectedEngine ?? status?.defaultEngine,
  );
  return {
    step: 0,
    selectedEngine: engine,
    selectedPermissionMode: safeMode,
    confirmFullAccess: safeMode === "full",
    selectedStarterId: status?.starterTasks?.[0]?.id ?? "workspace_tour",
  };
}

export function canAdvanceOnboardingStep(state: OnboardingWizardState): boolean {
  if (state.step === 2 && state.selectedPermissionMode === "full" && !state.confirmFullAccess) {
    return false;
  }
  return true;
}

export function onboardingWizardReducer(
  state: OnboardingWizardState,
  action: OnboardingWizardAction,
): OnboardingWizardState {
  switch (action.type) {
    case "next":
      if (!canAdvanceOnboardingStep(state)) return state;
      return { ...state, step: Math.min(3, state.step + 1) as OnboardingStepIndex };
    case "prev":
      return { ...state, step: Math.max(0, state.step - 1) as OnboardingStepIndex };
    case "goTo":
      if (action.step > 2 && state.selectedPermissionMode === "full" && !state.confirmFullAccess) {
        return state;
      }
      return { ...state, step: Math.max(0, Math.min(3, action.step)) as OnboardingStepIndex };
    case "selectEngine":
      return { ...state, selectedEngine: action.engine };
    case "selectPermission":
      return {
        ...state,
        selectedPermissionMode: action.mode,
        confirmFullAccess: action.mode === "full" ? state.confirmFullAccess : false,
      };
    case "setConfirmFullAccess":
      return { ...state, confirmFullAccess: action.confirmed };
    case "selectStarter":
      return { ...state, selectedStarterId: action.id };
    case "syncDefaults":
      return {
        step: 0,
        selectedEngine: action.engine,
        selectedPermissionMode: action.mode,
        confirmFullAccess: action.mode === "full",
        selectedStarterId: action.starterId || state.selectedStarterId,
      };
    default:
      return state;
  }
}
