// 独立的 Modot 全屏「图谱」内置应用：依托现有项目目录授权，以活体架构/逻辑推演/Vibe走向呈现整个工程。
import { useEffect, useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { api } from "./client";
import type { Conversation, WorkroomContext } from "./generated";
import { ProjectWorkroom } from "./ProjectWorkroom";
import { useUiLanguage } from "./UiLanguage";
import { WorkroomAtlas } from "./WorkroomAtlas";
import { SharedAtlasProjects } from "./SharedAtlasProjects";
import type { AtlasSharedOpened } from "./generated";
import type { WorkroomFileTarget } from "./WorkroomChangeLink";
import { ATLAS_WORKROOM_SAVED_EVENT, type AtlasActivity, type AtlasFocusRequest, type AtlasOpenTarget } from "./workroomAtlasData";

function normalizeCheckoutPath(value?: string | null) {
  return (value || "").replaceAll("\\", "/").replace(/\/+$/, "").toLowerCase();
}

function sameCheckoutPath(a?: string | null, b?: string | null) {
  const na = normalizeCheckoutPath(a);
  const nb = normalizeCheckoutPath(b);
  return !!na && na === nb;
}

type CheckoutThreadMatch = {
  thread: Conversation;
  context: WorkroomContext;
  root: WorkroomContext["roots"][number];
};

async function findMatchingCheckoutThread(
  candidates: Conversation[],
  target: { resourceId?: string; checkoutPath?: string; checkout?: "local" | "worktree" },
): Promise<CheckoutThreadMatch | null> {
  // 按最新活跃顺序逐条核对会话实际绑定的物理检出目录，绝不拿另一棵独立工作树或原目录会话顶替。
  for (const thread of candidates) {
    let ctx: WorkroomContext;
    try {
      ctx = await api<WorkroomContext>(
        "/api/v2/workroom?" + new URLSearchParams({ conversationId: thread.id }).toString(),
      );
    } catch {
      continue;
    }
    if (ctx.status !== "ready" || !ctx.roots.length) continue;
    const matchedRoot = target.checkoutPath
      ? (ctx.roots.find(root =>
          root.resourceId === target.resourceId
          && sameCheckoutPath(root.path, target.checkoutPath)
          && (!target.checkout || root.checkout === target.checkout))
        || ctx.roots.find(root =>
          sameCheckoutPath(root.path, target.checkoutPath)
          && (!target.checkout || root.checkout === target.checkout)))
      : (target.resourceId ? ctx.roots.find(root => root.resourceId === target.resourceId) : undefined);
    if (matchedRoot) {
      return { thread, context: ctx, root: matchedRoot };
    }
  }
  return null;
}

function AtlasEmptyGuide({
  reasonTitle, reasonBody, projectThreads, onPickThread, onOpenConversation, onCreateFolder,
}: {
  reasonTitle: string;
  reasonBody: string;
  projectThreads: Conversation[];
  onPickThread: (thread: Conversation) => void;
  onOpenConversation?: () => void;
  onCreateFolder?: () => void;
}) {
  const { t } = useUiLanguage();
  return (
    <div className="atlas-application-body atlas-empty-body" data-atlas-empty-guide>
      <div className="atlas-empty-card">
        <div className="atlas-empty-head">
          <span className="atlas-empty-mark" aria-hidden="true">图</span>
          <div>
            <h2>{reasonTitle}</h2>
            <p>{reasonBody}</p>
          </div>
        </div>
        {projectThreads.length > 0 ? (
          <div className="atlas-empty-projects">
            <div className="atlas-empty-section-title">{t("直接点选已有项目打开图谱")}</div>
            <div className="atlas-empty-grid">
              {projectThreads.map(thread => (
                <button
                  key={thread.id}
                  type="button"
                  className="atlas-empty-project-btn"
                  data-atlas-pick-project={thread.projectId || thread.id}
                  onClick={() => onPickThread(thread)}
                >
                  <span className="atlas-empty-project-name">{thread.projectName || t("未命名项目")}</span>
                  <span className="atlas-empty-project-meta">{t("会话")} · {thread.title || thread.id}</span>
                  <span className="atlas-empty-project-go">{t("立即加载图谱")} →</span>
                </button>
              ))}
            </div>
          </div>
        ) : (
          <p className="atlas-empty-hint">{t("当前还没有绑定代码目录的项目会话。回到对话页关联本地代码目录后，这里会自动展示项目列表。")}</p>
        )}
        <div className="atlas-empty-actions">
          {onOpenConversation && (
            <button type="button" className="atlas-empty-primary" data-atlas-go-chat onClick={onOpenConversation}>
              {t("前往对话页关联目录")}
            </button>
          )}
          {onCreateFolder && (
            <button type="button" className="atlas-empty-secondary" onClick={onCreateFolder}>
              {t("为当前会话创建工作文件夹")}
            </button>
          )}
        </div>
      </div>
    </div>
  );
}

function AtlasAppBody({
  visible, ownerConversation, resourceId, scopeRevision, checkoutPath, checkout, projectName, projectId,
  atlasActivity, workroomSaveSerial, focusRequest, projectThreads, candidateThreads, threadsPending, checkoutResolving,
  onAutoBindCheckout, onPickThread, onFocusApplied, onOpenFile, onAtlasWatch, onOpenConversation,
}: {
  visible: boolean;
  ownerConversation: string;
  resourceId: string;
  scopeRevision: string;
  checkoutPath: string;
  checkout: "local" | "worktree";
  projectName: string;
  projectId: string | null;
  atlasActivity?: AtlasActivity;
  workroomSaveSerial: number;
  focusRequest?: AtlasFocusRequest;
  projectThreads: Conversation[];
  candidateThreads: Conversation[];
  threadsPending?: boolean;
  checkoutResolving?: boolean;
  onAutoBindCheckout: (match: CheckoutThreadMatch) => void;
  onPickThread: (thread: Conversation) => void;
  onFocusApplied: (serial: number) => void;
  onOpenFile: (target: WorkroomFileTarget) => void;
  onAtlasWatch: (owner: string) => void;
  onOpenConversation?: () => void;
}) {
  const { t } = useUiLanguage();
  const watchOwner = visible && ownerConversation ? ownerConversation : "";
  useEffect(() => {
    if (!watchOwner) return;
    onAtlasWatch(watchOwner);
    return () => onAtlasWatch("");
  }, [watchOwner, onAtlasWatch]);

  const manualCandidateIds = useMemo(
    () => candidateThreads.map(item => item.id).join(","),
    [candidateThreads],
  );
  const manualMatchQuery = useQuery<CheckoutThreadMatch | null>({
    queryKey: ["atlas-manual-checkout-match", projectId, resourceId, checkoutPath, checkout, manualCandidateIds],
    queryFn: () => findMatchingCheckoutThread(candidateThreads, { resourceId, checkoutPath, checkout }),
    enabled: visible && !ownerConversation && !focusRequest && !!projectId && !threadsPending,
    staleTime: 5_000,
  });

  useEffect(() => {
    if (!visible || ownerConversation || focusRequest || !manualMatchQuery.data) return;
    onAutoBindCheckout(manualMatchQuery.data);
  }, [visible, ownerConversation, focusRequest, manualMatchQuery.data, onAutoBindCheckout]);

  if (!ownerConversation) {
    if ((threadsPending || checkoutResolving || (!focusRequest && manualMatchQuery.isPending)) && projectId) {
      return (
        <div className="atlas-application-body atlas-empty-body">
          <p className="workroom-atlas-message" role="status">{t("正在切换到该项目的授权会话以加载图谱…")}</p>
        </div>
      );
    }
    if (!focusRequest && manualMatchQuery.data) {
      return (
        <div className="atlas-application-body atlas-empty-body">
          <p className="workroom-atlas-message" role="status">{t("正在切换到该项目的授权会话以加载图谱…")}</p>
        </div>
      );
    }
    return (
      <AtlasEmptyGuide
        reasonTitle={t("当前项目暂无可用的授权会话")}
        reasonBody={t("Modot 的图谱按「已授权代码目录的会话」核验读权限并记录本轮改动。项目「{name}」暂未关联活跃会话，请先在对话页为该项目发起会话，或直接点选下方其他已有项目。", { name: projectName })}
        projectThreads={projectThreads}
        onPickThread={onPickThread}
        onOpenConversation={onOpenConversation}
      />
    );
  }

  const fileRevision = `${atlasActivity?.owner === ownerConversation ? atlasActivity.latest : ""}:${workroomSaveSerial}`;

  return (
    <div className="atlas-application-body" data-atlas-app-body>
      <WorkroomAtlas
        key={JSON.stringify([ownerConversation, resourceId, scopeRevision])}
        owner={{ conversationId: ownerConversation, resourceId, scopeRevision }}
        activity={atlasActivity}
        fileRevision={fileRevision}
        visible={visible}
        focusRequest={focusRequest}
        onFocusApplied={onFocusApplied}
        onOpenFile={onOpenFile}
      />
    </div>
  );
}

export default function AtlasApplicationPage({
  conversationId, visible, atlasActivity, focusRequest, onClearFocusRequest, onSelectBoundRoot, onFocusApplied,
  onOpenFile, onAtlasWatch, onSelectConversation, onOpenConversation, onOpenSharedProject,
}: {
  conversationId: string;
  visible: boolean;
  atlasActivity?: AtlasActivity;
  focusRequest?: AtlasFocusRequest;
  onClearFocusRequest: () => void;
  onSelectBoundRoot: (target: AtlasOpenTarget) => void;
  onFocusApplied: (serial: number) => void;
  onOpenFile: (target: WorkroomFileTarget) => void;
  onAtlasWatch: (owner: string) => void;
  onSelectConversation?: (id: string) => void;
  onOpenConversation?: () => void;
  onOpenSharedProject: (target: AtlasSharedOpened) => void;
}) {
  const { t } = useUiLanguage();
  const [pickedConversationId, setPickedConversationId] = useState("");
  const [showShared, setShowShared] = useState(false);
  const [workroomSaveSerial, setWorkroomSaveSerial] = useState(0);
  useEffect(() => {
    const onSaved = () => setWorkroomSaveSerial(value => value + 1);
    window.addEventListener(ATLAS_WORKROOM_SAVED_EVENT, onSaved);
    return () => window.removeEventListener(ATLAS_WORKROOM_SAVED_EVENT, onSaved);
  }, []);
  useEffect(() => {
    if (focusRequest) setShowShared(false);
  }, [focusRequest]);
  useEffect(() => { setPickedConversationId(""); }, [conversationId, focusRequest?.serial]);

  const threadsQuery = useQuery<{ threads: Conversation[] }>({
    queryKey: ["atlas-project-threads"],
    queryFn: () => api("/api/v2/conversations/threads"),
    enabled: visible,
    staleTime: 10_000,
  });
  useEffect(() => {
    if (visible && focusRequest && !focusRequest.conversationId && focusRequest.projectId) {
      void threadsQuery.refetch();
    }
  }, [visible, focusRequest?.serial]);

  // 保留全部合格活跃会话（按最新排序），供物理检出精准匹配；UI 空态卡片单独按项目去重展示。
  const eligibleThreads = useMemo(
    () => (threadsQuery.data?.threads || [])
      .filter(item => item.projectId && !item.archived && !item.readonlyEvidence && !item.subtaskOf)
      .slice()
      .sort((a, b) => (b.created || 0) - (a.created || 0)),
    [threadsQuery.data],
  );
  const projectThreads = useMemo(() => {
    const byProject = new Map<string, Conversation>();
    for (const row of eligibleThreads) {
      if (row.projectId && !byProject.has(row.projectId)) byProject.set(row.projectId, row);
    }
    return [...byProject.values()];
  }, [eligibleThreads]);

  const focusCandidates = useMemo(
    () => (focusRequest && !focusRequest.conversationId && focusRequest.projectId
      ? eligibleThreads.filter(item => item.projectId === focusRequest.projectId)
      : []),
    [eligibleThreads, focusRequest],
  );
  const focusCandidateIds = useMemo(() => focusCandidates.map(item => item.id).join(","), [focusCandidates]);
  const needFocusMatch = visible && !!focusRequest && !focusRequest.conversationId && !!focusRequest.projectId;
  const focusMatchQuery = useQuery<CheckoutThreadMatch | null>({
    queryKey: [
      "atlas-focus-checkout-match",
      focusRequest?.serial ?? 0,
      focusRequest?.projectId ?? "",
      focusRequest?.resourceId ?? "",
      focusRequest?.checkoutPath ?? "",
      focusRequest?.checkout ?? "",
      focusCandidateIds,
    ],
    queryFn: () => findMatchingCheckoutThread(focusCandidates, {
      resourceId: focusRequest?.resourceId,
      checkoutPath: focusRequest?.checkoutPath,
      checkout: focusRequest?.checkout,
    }),
    enabled: needFocusMatch && !threadsQuery.isPending,
    staleTime: 0,
  });

  // 工作间切到其他项目（与当前会话解耦）点「图谱」时，按实际物理检出路径精准匹配同目录的授权会话：
  // 命中时绑定该精确会话与资源（不改主聊天）；若目标检出确实没有可用会话，停留在目标检出展示绑定引导，绝不用其他检出的会话顶替。
  const effectiveBindingRequest = useMemo(() => {
    if (!focusRequest) return undefined;
    if (focusRequest.conversationId) return focusRequest;
    const matched = focusMatchQuery.data;
    if (matched) {
      return {
        conversationId: matched.thread.id,
        projectId: focusRequest.projectId,
        resourceId: matched.root.resourceId,
        originResourceId: matched.root.originResourceId,
        scopeRevision: matched.context.scopeRevision,
        checkoutPath: matched.root.path,
        checkout: matched.root.checkout,
        path: focusRequest.path,
        serial: focusRequest.serial,
      };
    }
    return focusRequest;
  }, [focusRequest, focusMatchQuery.data]);

  const [autoBoundRequest, setAutoBoundRequest] = useState<AtlasFocusRequest>();
  useEffect(() => { setAutoBoundRequest(undefined); }, [conversationId, focusRequest?.serial]);
  const activeBindingRequest = effectiveBindingRequest ?? autoBoundRequest;

  const effectiveConversationId = pickedConversationId || conversationId;

  function pickThread(thread: Conversation, followConversation: () => void) {
    setAutoBoundRequest(undefined);
    setPickedConversationId(thread.id);
    followConversation();
    onSelectConversation?.(thread.id);
  }

  function reasonFor(context: WorkroomContext) {
    if (context.status === "no_code") {
      return {
        title: t("当前会话所属项目还没有可读的代码目录"),
        body: t("图谱只能扫描已授权读取权限的代码目录。你可以直接在下方切换其他已有代码目录的项目，或回到对话页为当前项目添加代码目录。"),
      };
    }
    if (context.status === "readonly") {
      return {
        title: t("当前处于只读历史/委托视图"),
        body: t("只读审查视图不直接加载活体图谱。你可以直接在下方点选任一活跃项目打开图谱，或返回对话页切换会话。"),
      };
    }
    return {
      title: t("选择一个项目即可查看活体架构图谱"),
      body: t("图谱按已授权的代码目录与对应会话生成。你当前停留的聊天会话未绑定代码目录，直接点选下方任意已有项目即可立即加载（无需先切回聊天窗口）。"),
    };
  }

  return (
    <div className="atlas-application-surface" data-atlas-app>
      {showShared ? <SharedAtlasProjects visible={visible} onOpen={onOpenSharedProject} onClose={() => setShowShared(false)} /> : <ProjectWorkroom
        conversationId={effectiveConversationId}
        visible={visible}
        bindingRequest={activeBindingRequest}
        onSelectBoundRoot={onSelectBoundRoot}
        onClearBindingRequest={() => {
          setAutoBoundRequest(undefined);
          onClearFocusRequest();
        }}
        headerEnd={
          <div className="atlas-header-actions">
            <button type="button" className="atlas-header-pill" data-atlas-shared-projects aria-pressed={showShared}
              onClick={() => setShowShared(true)}>{t("共享仓库")}</button>
          </div>
        }
        renderUnavailable={({ context, createConversationFolder, followConversation }) => {
          const copy = reasonFor(context);
          return (
            <AtlasEmptyGuide
              reasonTitle={copy.title}
              reasonBody={copy.body}
              projectThreads={projectThreads}
              onPickThread={thread => pickThread(thread, followConversation)}
              onOpenConversation={onOpenConversation}
              onCreateFolder={context.status === "no_project" && effectiveConversationId ? createConversationFolder : undefined}
            />
          );
        }}
      >
        {(binding, context, followConversation) => (
          <AtlasAppBody
            visible={visible}
            ownerConversation={context.conversationId || ""}
            resourceId={binding.resourceId}
            scopeRevision={binding.scopeRevision}
            checkoutPath={binding.path}
            checkout={binding.checkout}
            projectName={context.project?.name || t("图谱")}
            projectId={context.project?.id || null}
            atlasActivity={atlasActivity}
            workroomSaveSerial={workroomSaveSerial}
            focusRequest={activeBindingRequest}
            projectThreads={projectThreads}
            candidateThreads={context.project?.id ? eligibleThreads.filter(item => item.projectId === context.project?.id) : []}
            threadsPending={threadsQuery.isPending}
            checkoutResolving={needFocusMatch && (threadsQuery.isPending || threadsQuery.isFetching || focusMatchQuery.isPending || focusMatchQuery.isFetching)}
            onAutoBindCheckout={match => {
              setAutoBoundRequest({
                conversationId: match.thread.id,
                projectId: context.project?.id,
                resourceId: match.root.resourceId,
                originResourceId: match.root.originResourceId,
                scopeRevision: match.context.scopeRevision,
                checkoutPath: match.root.path,
                checkout: match.root.checkout,
                serial: Date.now(),
              });
            }}
            onPickThread={thread => pickThread(thread, followConversation)}
            onFocusApplied={onFocusApplied}
            onOpenFile={onOpenFile}
            onAtlasWatch={onAtlasWatch}
            onOpenConversation={onOpenConversation}
          />
        )}
      </ProjectWorkroom>}
    </div>
  );
}
