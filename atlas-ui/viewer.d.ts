export type ChangeState = "unchanged" | "added" | "modified" | "removed";
export type AnnotationSource = "ai" | "config" | "doc" | "facts";
export type TurnKind = "behavior" | "fix" | "architecture";
export type ImpactScale = "local" | "cross_module" | "architectural";

export interface AtlasImpact {
  scale: ImpactScale;
  label: string;
  changedFileCount: number;
  changedModuleCount: number;
  changedModules?: string[];
  addedModules: string[];
  retiredModules: string[];
  bypassCallerCount: number;
  orphanCount: number;
  boundaryViolationCount: number;
  newEffectCount: number;
}

export interface AtlasLayer {
  id: string;
  title: string;
  emphasis: "primary" | "standard" | "peripheral";
  rank: number;
}

export interface AtlasModule {
  id: string;
  layerId: string;
  name: string;
  rawName?: string;
  scope: string;
  summary: string;
  autoSummary?: string;
  capabilities?: string[];
  detail?: string;
  annotationSource: AnnotationSource;
  stale: boolean;
  facts: string[];
  change: ChangeState;
  fileCount: number;
  changedCount: number;
  hasSubmodules?: boolean;
  submoduleCount?: number;
  paths: string[];
}

export interface AtlasRelationSubBreakdown {
  fromSub: string | null;
  toSub: string | null;
  calls: number;
  imports: number;
  weight: number;
  samples?: string[];
}

export interface AtlasRelation {
  from: string;
  to: string;
  label?: string;
  labelStale?: boolean;
  calls: number;
  imports: number;
  weight: number;
  primary?: boolean;
  protocol?: boolean;
  samples?: string[];
  subBreakdown?: AtlasRelationSubBreakdown[];
  change: ChangeState;
}

export interface AtlasExternalLink {
  moduleId: string;
  calls?: number;
  imports?: number;
  weight: number;
  samples?: string[];
  otherSubmodules?: string[];
}

export interface AtlasSubmodule {
  id: string;
  moduleId: string;
  name: string;
  summary: string;
  autoSummary?: string;
  annotationSource: AnnotationSource;
  stale: boolean;
  isHub: boolean;
  isTest: boolean;
  change: ChangeState;
  fileCount: number;
  changedCount: number;
  paths: string[];
  newPaths?: string[];
  facts: string[];
  externalIn: AtlasExternalLink[];
  externalOut: AtlasExternalLink[];
}

export interface AtlasSubmoduleRelation extends AtlasRelation {
  moduleId: string;
}

export interface AtlasFile {
  path: string;
  moduleId: string;
  submoduleId?: string | null;
  dir: string;
  summary: string;
  autoSummary?: string;
  detail?: string;
  annotationSource: AnnotationSource;
  stale: boolean;
  facts: string[];
  change: ChangeState;
  inCount: number;
  outCount: number;
  isHub?: boolean;
  entrypoints?: string[];
  effects?: string[];
}

export interface AtlasFileEdge {
  from: string;
  to: string;
  label?: string;
  labelStale?: boolean;
  calls: number;
  imports: number;
  added: number;
  toNames: string[];
  fromSymbols: string[];
  samples?: string[];
}

export interface AtlasFlowStep {
  path: string;
  symbolId?: string;
  symbolName?: string;
  moduleId: string;
  submoduleId?: string | null;
  label: string;
  changeNote?: string;
  change: ChangeState;
  verifiedLink: "start" | "direct" | "indirect" | "semantic";
  riskCount?: number;
  highRisk?: boolean;
}

export interface AtlasChangeFlow {
  id: string;
  title: string;
  trigger?: string;
  source: "ai" | "static";
  steps: AtlasFlowStep[];
}

export interface AtlasRisk {
  kind: "bypass" | "orphan" | "boundary" | "effect" | "ai_risk";
  severity: "info" | "warn" | "high";
  path: string;
  targetPath?: string;
  symbolId?: string;
  source: "static" | "ai";
  stale?: boolean;
  note: string;
  callers?: Array<{ id: string; path: string; name: string; moduleId: string }>;
}

export interface AtlasTurnMeta {
  createdAt?: string | null;
  firstAt?: string | null;
  latestAt?: string | null;
  scopeId?: string;
  title: string;
  topicTitle?: string;
  kind: TurnKind;
  summary?: string;
  beforeAfter?: { before: string; after: string } | null;
  turnCount: number;
}

export interface AtlasAnnotationCoverage {
  modulesAnnotated: number;
  modulesTotal: number;
  relationsAnnotated: number;
  relationsTotal: number;
  unannotatedModules: string[];
  unannotatedRelations: string[];
}

export interface AtlasChangeMap {
  available: boolean;
  nodes: Array<Pick<AtlasSymbolNode, "id" | "path" | "name" | "kind" | "startLine" | "endLine" | "change"> & {
    qualifiedName: string; moduleId: string; submoduleId?: string | null;
  }>;
  edges: Array<{
    source: string; target: string; sourcePath: string; targetPath: string;
    kind: string; line: number; count: number; change: "added" | "removed";
  }>;
  removedFiles: Array<{ path: string; moduleId: string; submoduleId?: string | null; change: "removed" }>;
  risks: AtlasRisk[];
}

export interface AtlasOverview {
  changeMap?: AtlasChangeMap;
  architectureRisks?: AtlasRisk[];
  mode: "4d" | "3d" | "2d";
  summary: string;
  impact: AtlasImpact;
  turn?: AtlasTurnMeta | null;
  annotationCoverage?: AtlasAnnotationCoverage;
  layers: AtlasLayer[];
  modules: AtlasModule[];
  relations: AtlasRelation[];
  submodules: AtlasSubmodule[];
  submoduleRelations: AtlasSubmoduleRelation[];
  files: AtlasFile[];
  fileEdges: AtlasFileEdge[];
  changeFlows: AtlasChangeFlow[];
  risks: AtlasRisk[];
  stats: {
    fileCount: number;
    changedFileCount: number;
    moduleCount: number;
    changedModuleCount: number;
  };
}

export interface AtlasSymbolNode {
  id: string;
  path: string;
  moduleId?: string;
  submoduleId?: string | null;
  name: string;
  qualifiedName: string;
  kind: string;
  startLine: number;
  endLine: number;
  exported: boolean;
  change: ChangeState;
  inCount: number;
  outCount: number;
  orphan: boolean;
  summary?: string;
  detail?: string;
  annotationSource?: AnnotationSource;
  stale?: boolean;
  signature?: string;
  doc?: string;
  entrypoint?: { kind: string; name: string; signature?: string };
  effects?: string[];
}

export interface AtlasSymbolEdge {
  path?: string;
  source: string;
  target: string;
  sourcePath?: string;
  targetPath?: string;
  sourceName?: string;
  targetName?: string;
  kind: string;
  line: number;
  label?: string;
  labelStale?: boolean;
  change: ChangeState;
}

export interface AtlasSymbolsPayload {
  nodes: AtlasSymbolNode[];
  internalEdges: AtlasSymbolEdge[];
  externalEdges: AtlasSymbolEdge[];
  blastRadius: Array<{ symbolId: string; distance: number }>;
  unresolvedCount: number;
}

export interface AtlasTimelineTurn {
  id: string;
  seq: number;
  topicId: string;
  topicTitle: string;
  title: string;
  kind: TurnKind;
  summary: string;
  beforeAfter?: { before: string; after: string } | null;
  createdAt: string;
  changedCount: number;
  scale: ImpactScale;
  scaleLabel: string;
}

export interface AtlasTimelineBatch {
  firstAt?: string;
  id: string;
  title: string;
  turnCount: number;
  latestSeq: number;
  latestAt: string;
  latestKind: TurnKind;
  scale: ImpactScale;
  scaleLabel: string;
  changedCount: number;
  turns: AtlasTimelineTurn[];
}

export interface AtlasTimelineBaseline {
  id: string;
  title: string;
  createdAt: string;
  revision: string;
}

export interface AtlasTimeline {
  activeScope: string;
  hasGit: boolean;
  canCompareMaster: boolean;
  workingChangedCount: number;
  hasUnrecorded: boolean;
  latestTurnId: string | null;
  baseline?: AtlasTimelineBaseline | null;
  hasSinceBaseline?: boolean;
  batches: AtlasTimelineBatch[];
  repositoryTurns?: Array<Pick<AtlasTimelineTurn, "id" | "title" | "createdAt" | "kind" | "changedCount" | "seq"> & {
    scopeId: string; current: boolean; checkout: string; label: string;
  }>;
  retainedScopes?: Array<{
    id: string; label: string; runId?: string; firstAt?: string; latestAt?: string;
    timeKind?: "change" | "run"; hasChanges?: boolean;
  }>;
}

export interface AtlasProgress {
  step?: number;
  totalSteps?: number;
  percent: number;
  stage?: string;
  label: string;
  detail?: string;
  elapsedMs?: number;
}

export interface AtlasGraphPayload {
  runId: string;
  revision: string;
  activeScope?: string;
  /** A saved working graph is visible while this checkout's history loads. */
  timelinePending?: boolean;
  projectName: string;
  worktreePath?: string;
  hasGit?: boolean;
  canCompareMaster?: boolean;
  gitChangeCount?: number;
  overview: AtlasOverview;
  timeline?: AtlasTimeline | null;
  symbols?: AtlasSymbolsPayload | null;
}

export interface AtlasViewerSource {
  path: string;
  startLine: number;
  endLine: number;
  text: string;
  historical?: boolean;
  sha256?: string;
}

export type AtlasAnnotationLayer = "4d" | "3d" | "2d" | "1d";
export type AtlasAnnotationTarget =
  | { scope: "all" }
  | { scope: "layer"; layer: AtlasAnnotationLayer }
  | { scope: "node"; layer: AtlasAnnotationLayer; targetId: string };

export type AtlasLocale = "zh" | "en";

export interface AtlasViewerOptions {
  root: HTMLElement | ShadowRoot;
  css?: string;
  theme?: "dark" | "light";
  locale?: AtlasLocale | string;
  loadSymbols?: (signal: AbortSignal) => Promise<AtlasSymbolsPayload>;
  loadFileSymbols?: (path: string, signal: AbortSignal) => Promise<AtlasSymbolsPayload & { path?: string; peerNodes?: AtlasSymbolNode[] }>;
  searchGraph?: (query: string, filter: "all" | "changed" | "orphan", signal: AbortSignal) => Promise<{ results: Array<{ kind: string; tag: string; id: string; name: string; sub?: string; path?: string; moduleId?: string; submoduleId?: string }>; totalMatched: number }>;
  loadSource?: (symbolId: string, signal: AbortSignal) => Promise<AtlasViewerSource>;
  onOpenExternalSource?: (symbolId: string, source: AtlasViewerSource, signal: AbortSignal) => Promise<void>;
  loadDiff?: (path: string, signal: AbortSignal) => Promise<{ path: string; text: string }>;
  loadSymbolDiff?: (symbolId: string, signal: AbortSignal) => Promise<{ path: string; text: string }>;
  onSelectScope?: (scope: string) => void | Promise<void>;
  onSelectFile?: (path: string) => void;
  onPinBaseline?: (title?: string) => void | Promise<void>;
  onRefresh?: () => void | Promise<void>;
  onAnnotate?: (target: AtlasAnnotationTarget) => Promise<{ ok: boolean; error?: string }>;
  onDispatchAgent?: (prompt: string, opts?: { target?: "current" | "new" }) => Promise<{ ok: boolean; unsupported?: boolean; conversationId?: string; error?: string }>;
  onLocaleChange?: (locale: AtlasLocale) => void;
  hideBrand?: boolean;
  onLayoutChange?: (layout: { inspectorOpen: boolean; dock: "right" | "bottom" | "float"; width: number; height: number }) => void;
}

export interface AtlasUpdateNotice {
  message: string;
  actionLabel?: string;
  onAction?: () => void;
}

export interface AtlasViewerController {
  setGraph(payload: AtlasGraphPayload | null, notice?: string, requestedScope?: string): void;
  setSubBar(node: HTMLElement | null): void;
  setStatus(text: string, tone?: "info" | "warn" | "error"): void;
  setProgress?(progress: AtlasProgress | null): void;
  setUpdateNotice?(notice: AtlasUpdateNotice | null): void;
  setTheme?(theme: "dark" | "light", opts?: { fromHost?: boolean }): void;
  setLocale?(locale: AtlasLocale | string, opts?: { fromHost?: boolean }): void;
  getLocale?(): AtlasLocale;
  setBusy(busy: boolean): void;
  setHostCapabilities?(caps: { canDispatchAgent?: boolean; canDispatchBackground?: boolean }): void;
  setDisplayModeAction(spec: { label: string; onClick: () => void } | null): void;
  focusFile(path: string): void;
  destroy(): void;
}

export function normalizeAtlasLocale(raw?: string): AtlasLocale;
export function mountAtlasViewer(options: AtlasViewerOptions): AtlasViewerController;
