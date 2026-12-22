// 解析工作间的项目和实际检出目录，按资料范围版本确认打开结果。
import { useEffect, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api, loadJSON, saveJSON, workbenchBootstrapPath, wsPath } from "./client";
import type { ConversationScope, Project, WorkroomContext, WorkroomOpened } from "./generated";
import type { WorkroomFileTarget } from "./WorkroomChangeLink";

export type WorkroomBindingRequest = {
  conversationId?: string;
  projectId?: string;
  resourceId: string;
  originResourceId?: string;
  scopeRevision?: string;
  checkoutPath?: string;
  checkout?: "local" | "worktree";
  kind?: WorkroomFileTarget["kind"];
};

function normalizeCheckoutPath(value?: string | null) {
  return (value || "").replaceAll("\\", "/").replace(/\/+$/, "").toLowerCase();
}

function sameCheckoutPath(a?: string | null, b?: string | null) {
  const na = normalizeCheckoutPath(a);
  const nb = normalizeCheckoutPath(b);
  return !!na && na === nb;
}

export function useProjectWorkroomBinding(
  conversationId: string,
  visible: boolean,
  bindingRequest: WorkroomBindingRequest | undefined,
  onClearBindingRequest: () => void,
) {
  const queryClient = useQueryClient();
  const [selection, setSelection] = useState(() => loadJSON<string>("workroom-selection", "follow"));
  const [roots, setRoots] = useState(() => loadJSON<Record<string, string>>("workroom-project-roots", {}));
  const [opened, setOpened] = useState<{ key: string; targetKey: string; value: WorkroomOpened }>();
  const [error, setError] = useState("");
  const [retry, setRetry] = useState(0);
  useEffect(() => { saveJSON("workroom-selection", selection); }, [selection]);

  const source: Record<string, string> = bindingRequest
    ? (bindingRequest.conversationId
        ? { conversationId: bindingRequest.conversationId }
        : bindingRequest.projectId
          ? { projectId: bindingRequest.projectId }
          : {})
    : selection === "follow" ? (conversationId ? { conversationId } : {}) : { projectId: selection };
  const sourceKey = JSON.stringify(source);
  const projects = useQuery<{ projects: Project[] }>({
    queryKey: ["workroom-projects"],
    queryFn: () => api("/api/v2/projects"),
    enabled: visible,
    staleTime: 5000,
    placeholderData: (prev) => prev,
  });
  const view = useQuery<WorkroomContext>({
    queryKey: ["workroom-context", sourceKey, bindingRequest?.scopeRevision],
    queryFn: () => api("/api/v2/workroom?" + new URLSearchParams(source).toString()),
    enabled: visible,
    staleTime: 2000,
    placeholderData: (prev) => prev,
    refetchInterval: visible ? 2500 : false,
  });
  const context = view.data;
  const chatSource = { conversationId };
  const pinned = visible && !!source.projectId && !!conversationId;
  const chatView = useQuery<WorkroomContext>({
    queryKey: ["workroom-context", JSON.stringify(chatSource), undefined],
    queryFn: () => api("/api/v2/workroom?" + new URLSearchParams(chatSource).toString()),
    enabled: pinned, refetchInterval: pinned ? 2500 : false,
  });
  const liveChat = source.conversationId ? context : pinned && !chatView.error ? chatView.data : undefined;
  useEffect(() => {
    if (!visible || !liveChat?.conversationId) return;
    const queryKey = ["scope", liveChat.conversationId];
    const cached = queryClient.getQueryData<ConversationScope>(queryKey);
    if (cached && cached.revision !== liveChat.scopeRevision)
      void queryClient.invalidateQueries({ queryKey, exact: true });
  }, [visible, liveChat?.conversationId, liveChat?.scopeRevision, queryClient]);

  const rootPreferenceKey = sourceKey + ":" + JSON.stringify(context?.importLocation ?? null);
  const matchRequestedRoot = (rootsList: WorkroomContext["roots"] | undefined) => {
    if (!rootsList || !bindingRequest) return undefined;
    if (bindingRequest.checkoutPath) {
      return (
        rootsList.find(item =>
          item.resourceId === bindingRequest.resourceId
          && sameCheckoutPath(item.path, bindingRequest.checkoutPath)
          && (!bindingRequest.checkout || item.checkout === bindingRequest.checkout))
        || rootsList.find(item =>
          sameCheckoutPath(item.path, bindingRequest.checkoutPath)
          && (!bindingRequest.checkout || item.checkout === bindingRequest.checkout))
      );
    }
    return (
      rootsList.find(item => item.resourceId === bindingRequest.resourceId)
      || (!bindingRequest.scopeRevision && bindingRequest.originResourceId
        ? rootsList.find(item => item.originResourceId === bindingRequest.originResourceId)
        : undefined)
    );
  };
  const requestedMatch = matchRequestedRoot(context?.roots);
  // 已经核验并打开过同一检出目录后，若仅因会话粘贴/增删附件导致 scopeRevision 递增（目录与资源未变），
  // 保持当前检出绑定不闪退，后台立即用最新 scopeRevision 重新向后端核验。
  const requestScopeMatches = !bindingRequest?.scopeRevision
    || bindingRequest.scopeRevision === context?.scopeRevision
    || (!!opened && !!requestedMatch
      && opened.value.resourceId === requestedMatch.resourceId
      && sameCheckoutPath(opened.value.path, requestedMatch.path));
  const selectedRoot = bindingRequest
    ? (bindingRequest.conversationId
        ? (requestScopeMatches && context?.conversationId === bindingRequest.conversationId
            ? requestedMatch
            : undefined)
        : (requestScopeMatches && context?.project?.id === bindingRequest.projectId
            ? requestedMatch
            : undefined))
    : context?.roots.find(root => root.originResourceId === roots[rootPreferenceKey]) ||
      context?.roots.find(root => root.resourceId === context.importLocation?.resourceId) ||
      context?.roots.find(root => root.originResourceId === roots[context.project?.id || ""]) || context?.roots[0];
  const chatRoot = pinned && liveChat?.status === "ready" && liveChat.conversationId === conversationId && liveChat.project?.id === source.projectId
    ? liveChat.roots.find(item =>
        item.originResourceId === selectedRoot?.originResourceId
        && sameCheckoutPath(item.path, selectedRoot?.path))
    : undefined;
  const root = chatRoot ?? selectedRoot;
  const bindingContext = chatRoot ? liveChat : context;
  const bindingSource = chatRoot ? chatSource : source;
  const locationUnavailable = !!bindingRequest && !!context && !root;
  const targetKey = JSON.stringify(bindingSource) + ":" + (root?.resourceId || "") + ":" + normalizeCheckoutPath(root?.path);
  const key = JSON.stringify(bindingSource) + ":" + (bindingContext?.scopeRevision || "") + ":" + (root?.resourceId || "");
  useEffect(() => {
    let live = true;
    if (!visible || !bindingContext || bindingContext.status !== "ready" || !root || opened?.key === key && !error) return;
    setError("");
    api<WorkroomOpened>("/api/v2/workroom/open", { ...bindingSource, resourceId: root.resourceId, scopeRevision: bindingContext.scopeRevision })
      .then(async value => {
        if (!live) return;
        const boot = queryClient.getQueryData<{ workspaces?: { id: string }[] }>(["policy-v2"]);
        const prefetchTasks: Promise<unknown>[] = [];
        if (!boot?.workspaces?.some(ws => ws.id === value.workspaceId)) {
          prefetchTasks.push(
            queryClient
              .fetchQuery({
                queryKey: ["policy-v2"],
                queryFn: () => api(workbenchBootstrapPath),
              })
              .catch(() => undefined),
          );
        }
        if (!queryClient.getQueryData(["files", value.workspaceId, ""])) {
          prefetchTasks.push(
            queryClient
              .prefetchQuery({
                queryKey: ["files", value.workspaceId, ""],
                queryFn: () => api(wsPath(value.workspaceId) + "/files?path="),
                staleTime: 2000,
              })
              .catch(() => undefined),
          );
        }
        if (prefetchTasks.length) {
          await Promise.all(prefetchTasks);
        }
        if (!live) return;
        setOpened({ key, targetKey, value });
      })
      .catch(reason => { if (live) setError(reason instanceof Error ? reason.message : String(reason)); });
    return () => { live = false; };
  }, [key, targetKey, visible, retry]);
  const sameVerifiedTarget = !!opened && opened.targetKey === targetKey
    && opened.value.resourceId === root?.resourceId
    && sameCheckoutPath(opened.value.path, root?.path);
  const readyBinding = !view.error && !error && context?.status === "ready" && (opened?.key === key || sameVerifiedTarget) &&
    opened && opened.value.resourceId === root?.resourceId && bindingContext ? { opened: opened.value, context: bindingContext } : undefined;

  function selectProject(value: string) {
    onClearBindingRequest();
    setError("");
    setSelection(value);
  }

  function selectRoot(id: string, onSelectBoundRoot?: (next: WorkroomBindingRequest) => void) {
    const next = context?.roots.find(item => item.originResourceId === id);
    if (bindingRequest && onSelectBoundRoot && context && next) {
      // 图谱可能由另一项目的工作间打开。换根只替换当前检出，清掉旧文件定位，不切回主聊天。
      onSelectBoundRoot({
        conversationId: context.conversationId ?? undefined,
        projectId: context.project?.id,
        resourceId: next.resourceId,
        originResourceId: next.originResourceId,
        scopeRevision: context.scopeRevision,
        checkoutPath: next.path,
        checkout: next.checkout,
      });
    } else if (bindingRequest) {
      setSelection("follow");
      onClearBindingRequest();
    }
    const value = { ...roots, [rootPreferenceKey]: id };
    setRoots(value);
    saveJSON("workroom-project-roots", value);
  }

  function followConversation() {
    onClearBindingRequest();
    setSelection("follow");
  }

  function refreshBinding() {
    setError("");
    setOpened(undefined);
    setRetry(value => value + 1);
    void view.refetch();
    void projects.refetch();
  }

  async function attachRepository(conversation: string, scopeRevision: string) {
    try {
      const path = await window.workbench.chooseProject();
      if (!path) return false;
      await api<{ resourceId: string }>("/api/v2/workroom/attach-repository", {
        conversationId: conversation, path, scopeRevision, confirm: true,
      });
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["scope", conversation], exact: true }),
        view.refetch(),
      ]);
      return true;
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
      return false;
    }
  }

  function createConversationFolder() {
    void api("/api/v2/workroom/folders", { conversationId }).then(() => view.refetch()).catch(error => setError(error.message));
  }

  return {
    selection, projects: projects.data?.projects, context, root, readyBinding, locationUnavailable,
    bindingError: view.error || error ? error || (view.error instanceof Error ? view.error.message : "无法读取项目范围。") : undefined,
    selectProject, selectRoot, followConversation, refreshBinding, attachRepository, createConversationFolder,
  };
}
